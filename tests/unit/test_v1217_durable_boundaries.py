"""Synthetic idempotency and pin-order checks without a database or replay."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from triggertrade.canonical_json import canonical_json_digest
from triggertrade.position_config_pins import PositionConfigPinError, build_position_config_pin, position_rules_content_digest
from types import SimpleNamespace
from triggertrade.persistence.postgres import OwnerStateConflict
from triggertrade.persistence import set_v1217_store, position_v1217_store, set_v1217_monitor
from triggertrade.persistence import position_construction_workflow
from triggertrade.persistence import v1217_order_lineage
from triggertrade.position_rules.construction import PositionConstructionCommand
from triggertrade.position_rules.handler import _rules_version_payload
from triggertrade.position_rules.v1217 import evaluate_position_v1217
from triggertrade.research_v2_canonical_v1217 import evaluate_research_v1217_decision
from triggertrade.portfolio_current_booking import evaluate_current_portfolio_booking
from tests.unit.test_portfolio_grants_b8b import policy_for, portfolio_state
from tests.unit.test_portfolio_current_booking_b8c import policy as booking_policy
from tests.unit.test_capital_grants import venue_facts
from triggertrade.set_engine import cancellation
from triggertrade.set_engine.cancellation import (
    F013Action, F013EvaluationRequest, F013EvaluationResult, F013OrderPlacedBinding,
    F013PendingValidity, F013PredicateObservation, F013PredicateStatus, F013TerminalBinding,
)
from tests.unit.test_v1217_situation_position import NOW, _TestPolicy, _build_v6_grant, _handoff, _request, _rules


@dataclass
class _Record:
    payload: dict
    payload_digest: str


class _State:
    def __init__(self):
        self.rows = {}

    def put_if_absent(self, *, owner, state_type, state_id, payload):
        key = (owner, state_type, state_id)
        digest = canonical_json_digest(payload)
        if key in self.rows:
            if self.rows[key].payload_digest != digest:
                raise OwnerStateConflict("changed")
            return self.rows[key], False
        record = _Record(payload, digest)
        self.rows[key] = record
        return record, True

    def get(self, *, owner, state_type, state_id):
        return self.rows.get((owner, state_type, state_id))


class _Messages:
    def __init__(self):
        self.rows = {}

    def lock_frontier_head(self, **kwargs):
        return None

    def append_frontier_outbox(self, **kwargs):
        row, inserted = self.append_outbox(**kwargs)
        return row, None, inserted

    def append_outbox(self, **kwargs):
        key = kwargs["message_id"]
        digest = canonical_json_digest(kwargs["payload"])
        if key in self.rows and self.rows[key].payload_digest != digest:
            raise ValueError("outbox conflict")
        inserted = key not in self.rows
        self.rows[key] = _Record(kwargs["payload"], digest)
        return self.rows[key], inserted


def test_set_v1217_durable_boundary_is_idempotent_and_freezes_condition(monkeypatch):
    state, messages = _State(), _Messages()
    monkeypatch.setattr(set_v1217_store, "OwnerStateStore", lambda _: state)
    monkeypatch.setattr(set_v1217_store, "DurableMessageStore", lambda _: messages)
    store = set_v1217_store.SetV1217Store(object())
    frozen = {"conditions": [{"condition_id": "expiry-condition", "operator": "GT", "threshold": "1"}]}
    first = store.resolve_and_record(request=_request(), frozen_condition=frozen)
    second = store.resolve_and_record(request=_request(), frozen_condition=frozen)
    assert first.result_inserted and first.outbox_inserted
    assert not second.result_inserted and not second.outbox_inserted
    assert first.situation.handoff["market_handoff"]["snapshot"].get("direction") is None
    assert messages.rows[first.situation.decision_cycle_id].payload_digest == canonical_json_digest(first.situation.handoff)
    with pytest.raises(set_v1217_store.SetV1217Conflict):
        store.resolve_and_record(
            request=_request(),
            frozen_condition={"conditions": [{"condition_id": "expiry-condition", "operator": "GT", "threshold": "2"}]},
        )
    from dataclasses import replace

    changed_provenance = dict(_request().set_provenance)
    changed_provenance["configuration_content_digest"] = "b" * 64
    with pytest.raises(set_v1217_store.SetV1217Conflict):
        store.resolve_and_record(
            request=replace(_request(), set_provenance=changed_provenance),
            frozen_condition=frozen,
        )


def test_position_v1217_pins_before_policy_and_replay_is_stable(monkeypatch):
    events = []
    state, messages = _State(), _Messages()

    class _Pins:
        def pin(self, **kwargs):
            events.append("pin")
            assert kwargs["allow_v1217"] is True
            return None, True

    class _Policy(_TestPolicy):
        def decide(self, handoff):
            assert events == ["pin"] or events == ["pin", "pin"]
            events.append("decide")
            return super().decide(handoff)

    monkeypatch.setattr(position_v1217_store, "OwnerStateStore", lambda _: state)
    monkeypatch.setattr(position_v1217_store, "DurableMessageStore", lambda _: messages)
    monkeypatch.setattr(position_v1217_store, "PositionConfigPinStore", lambda _: _Pins())
    store = position_v1217_store.PositionV1217Store(object())
    first = store.evaluate_and_record(
        market_handoff=_handoff(), rules_version=_rules(), occurred_at=NOW,
        direction_policy=_Policy("LONG"),
    )
    assert first.inserted and events == ["pin", "decide"]
    events.clear()
    second = store.evaluate_and_record(
        market_handoff=_handoff(), rules_version=_rules(), occurred_at=NOW,
        direction_policy=_Policy("LONG"),
    )
    assert not second.inserted and events == ["pin", "decide"]
    assert first.payload_digest == second.payload_digest


def test_v1217_config_pin_is_explicit_and_binds_exact_handoff():
    handoff = _handoff()
    with pytest.raises(PositionConfigPinError):
        build_position_config_pin(
            position_decision_id="pd-v1217", market_handoff=handoff,
            rules_version=_rules(), pinned_at=NOW,
        )
    pin = build_position_config_pin(
        position_decision_id="pd-v1217", market_handoff=handoff,
        rules_version=_rules(), pinned_at=NOW, allow_v1217=True,
    )
    assert pin.market_handoff_digest == canonical_json_digest(handoff)
    assert pin.configuration_content_digest == position_rules_content_digest(_rules())
    assert pin.decision_cycle_id == handoff["market_handoff"]["decision_cycle_id"]


def test_v1217_monitor_checks_lineage_before_reusing_f013(monkeypatch):
    state = _State()
    handoff = _handoff()
    result_id = handoff["market_handoff"]["set_result_id"]
    state.put_if_absent(
        owner="SET", state_type="SET_V1217_SITUATION", state_id=result_id,
        payload={"set_v1217_situation": {"handoff": handoff}},
    )

    class _Monitor:
        def evaluate(self, request):
            return F013EvaluationResult(
                pending_validity=F013PendingValidity.DEFERRED_UNBOUND,
                action=F013Action.NO_MESSAGE, reason_code="TEST", signal_id=None,
                signal_payload=None, outbox_inserted=False, state_inserted=False,
            )

    monkeypatch.setattr(set_v1217_monitor, "OwnerStateStore", lambda _: state)
    monkeypatch.setattr(set_v1217_monitor, "DurableMessageStore", lambda _: _Messages())
    monkeypatch.setattr(set_v1217_monitor, "F013PendingEntryMonitor", lambda _: _Monitor())
    monitor = set_v1217_monitor.SetV1217Monitor(object())
    assert monitor.handoff_if_current(set_result_id=result_id, as_of=NOW) == handoff
    request = F013EvaluationRequest(
        decision_cycle_id=handoff["market_handoff"]["decision_cycle_id"],
        set_result_id=result_id, tranche_id="tranche-1", symbol="BTCUSDT",
        condition_record_id="condition-record-1", evaluated_at=NOW,
        source_event_id="observation-1", placement=None,
    )
    assert monitor.evaluate_pending(request).reason_code == "TEST"
    from dataclasses import replace

    with pytest.raises(set_v1217_monitor.SetV1217MonitorError):
        monitor.evaluate_pending(replace(request, condition_record_id="wrong"))


def test_v1217_f013_cancellation_deferred_duplicate_and_terminal(monkeypatch):
    state, messages = _State(), _Messages()
    monkeypatch.setattr(set_v1217_store, "OwnerStateStore", lambda _: state)
    monkeypatch.setattr(set_v1217_store, "DurableMessageStore", lambda _: messages)
    monkeypatch.setattr(cancellation, "OwnerStateStore", lambda _: state)
    monkeypatch.setattr(cancellation, "DurableMessageStore", lambda _: messages)
    monkeypatch.setattr(set_v1217_monitor, "OwnerStateStore", lambda _: state)
    monkeypatch.setattr(set_v1217_monitor, "DurableMessageStore", lambda _: messages)
    set_store = set_v1217_store.SetV1217Store(object())
    situation = set_store.resolve_and_record(
        request=_request(),
        frozen_condition={"conditions": [{"condition_id": "break-invalid", "operator": "GT", "threshold": "1"}]},
    ).situation
    monitor = set_v1217_monitor.SetV1217Monitor(object())
    observation = F013PredicateObservation(
        condition_id="break-invalid", status=F013PredicateStatus.AVAILABLE,
        observed_value="2", evidence_digest="a" * 64, evidence_effective_at=NOW,
    )
    request = F013EvaluationRequest(
        decision_cycle_id=situation.decision_cycle_id, set_result_id=situation.set_result_id,
        tranche_id="tranche-v1217", symbol="BTCUSDT", condition_record_id="condition-record-1",
        evaluated_at=NOW, source_event_id="observation-1", placement=None,
        observations=(observation,),
    )
    before = monitor.evaluate_pending(request)
    assert before.signal_payload is None and before.pending_validity.value == "DEFERRED_UNBOUND"
    assert state.get(owner="SET", state_type="SET_V1217_INVALIDATED", state_id=situation.set_result_id) is not None
    from dataclasses import replace

    placement = F013OrderPlacedBinding(
        decision_cycle_id=situation.decision_cycle_id, set_result_id=situation.set_result_id,
        tranche_id="tranche-v1217", symbol="BTCUSDT", client_order_link_id="client-v1217",
        exchange_order_id="exchange-v1217", order_placed_at=NOW, lifecycle_revision=1,
    )
    placed = replace(request, placement=placement)
    first = monitor.evaluate_pending(placed)
    second = monitor.evaluate_pending(placed)
    assert first.pending_validity.value == "INVALID"
    assert first.signal_payload is not None and first.outbox_inserted
    assert second.signal_id == first.signal_id and not second.outbox_inserted
    assert monitor.handoff_if_current(set_result_id=situation.set_result_id, as_of=NOW) is None
    terminal = F013TerminalBinding(
        decision_cycle_id=situation.decision_cycle_id, set_result_id=situation.set_result_id,
        tranche_id="tranche-v1217", symbol="BTCUSDT", event_type="ENTRY_TERMINAL",
        occurred_at=NOW, lifecycle_revision=2,
    )
    stopped = monitor.evaluate_pending(replace(request, placement=placement, terminal=terminal))
    assert stopped.pending_validity.value == "STOPPED" and stopped.signal_payload is None
    assert state.get(owner="SET", state_type="SET_V1217_TERMINAL", state_id=situation.set_result_id) is not None


def test_preplacement_valid_observation_is_recorded_without_cancel_signal(monkeypatch):
    state, messages = _State(), _Messages()
    monkeypatch.setattr(set_v1217_store, "OwnerStateStore", lambda _: state)
    monkeypatch.setattr(set_v1217_store, "DurableMessageStore", lambda _: messages)
    monkeypatch.setattr(cancellation, "OwnerStateStore", lambda _: state)
    monkeypatch.setattr(cancellation, "DurableMessageStore", lambda _: messages)
    monkeypatch.setattr(set_v1217_monitor, "OwnerStateStore", lambda _: state)
    monkeypatch.setattr(set_v1217_monitor, "DurableMessageStore", lambda _: messages)
    situation = set_v1217_store.SetV1217Store(object()).resolve_and_record(
        request=_request(),
        frozen_condition={"conditions": [{"condition_id": "break-invalid", "operator": "GT", "threshold": "1"}]},
    ).situation
    observation = F013PredicateObservation(
        condition_id="break-invalid", status=F013PredicateStatus.AVAILABLE,
        observed_value="0", evidence_digest="a" * 64, evidence_effective_at=NOW,
    )
    request = F013EvaluationRequest(
        decision_cycle_id=situation.decision_cycle_id, set_result_id=situation.set_result_id,
        tranche_id="tranche-v1217", symbol="BTCUSDT", condition_record_id="condition-record-1",
        evaluated_at=NOW, source_event_id="valid-observation", placement=None,
        observations=(observation,),
    )
    result = set_v1217_monitor.SetV1217Monitor(object()).evaluate_pending(request)
    assert result.pending_validity is F013PendingValidity.DEFERRED_UNBOUND and result.signal_payload is None
    assert state.get(owner="SET", state_type="SET_V1217_INVALIDATED", state_id=situation.set_result_id) is None
    validity = state.get(owner="SET", state_type="SET_V1217_PRE_ADMISSION_VALIDITY", state_id=situation.set_result_id)
    assert validity.payload["set_v1217_validity"]["status"] == "VALID"
    terminal = F013TerminalBinding(
        decision_cycle_id=situation.decision_cycle_id, set_result_id=situation.set_result_id,
        tranche_id="tranche-v1217", symbol="BTCUSDT", event_type="ENTRY_TERMINAL",
        occurred_at=NOW, lifecycle_revision=1,
    )
    from dataclasses import replace
    stopped = set_v1217_monitor.SetV1217Monitor(object()).evaluate_pending(
        replace(request, source_event_id="terminal-observation", terminal=terminal),
    )
    assert stopped.pending_validity is F013PendingValidity.STOPPED
    assert state.get(owner="SET", state_type="SET_V1217_TERMINAL", state_id=situation.set_result_id) is not None
    assert set_v1217_monitor.SetV1217Monitor(object()).handoff_if_current(
        set_result_id=situation.set_result_id, as_of=NOW,
    ) is None


def test_v1217_construction_workflow_persists_v6_and_order_spec(monkeypatch):
    state = _State()
    recorded = {}

    class _ConstructionStore:
        def record(self, **kwargs):
            assert kwargs["allow_v1217"] is True
            recorded["construction"] = kwargs["construction_result"]
            return _Record(kwargs["construction_result"], canonical_json_digest(kwargs["construction_result"])), True

    class _SpecStore:
        def record(self, **kwargs):
            assert kwargs["allow_v1217"] is True
            recorded["spec"] = kwargs["order_spec"]
            return _Record(kwargs["order_spec"], canonical_json_digest(kwargs["order_spec"])), True

    monkeypatch.setattr(position_construction_workflow, "OwnerStateStore", lambda _: state)
    monkeypatch.setattr(position_construction_workflow, "PositionConstructionStore", lambda _: _ConstructionStore())
    monkeypatch.setattr(position_construction_workflow, "OrderSpecStore", lambda _: _SpecStore())
    rules = _rules()
    opportunity = evaluate_position_v1217(
        market_handoff=_handoff(), rules_version=rules, occurred_at=NOW,
        direction_policy=_TestPolicy("LONG"),
    )
    pin = build_position_config_pin(
        position_decision_id=opportunity.evaluation.position_decision_id,
        market_handoff=opportunity.market_handoff, rules_version=rules,
        pinned_at=NOW, allow_v1217=True,
    )
    monkeypatch.setattr(
        position_construction_workflow, "PositionConfigPinStore",
        lambda _: SimpleNamespace(get_by_position_decision_id=lambda **kwargs: SimpleNamespace(pin=pin)),
    )
    source_state = {"position_opportunity_state": {
        "state_version": 2, "methodology_version": "v1.2.17",
        "market_handoff_contract_version": 5, "approve_reject_contract_version": 6,
        "decision": opportunity.initial_decision["position_decision"],
        "evaluation": opportunity.evaluation.to_payload()["position_opportunity"],
        "source_contracts": {"market_handoff": opportunity.market_handoff},
        "source_configuration": {
            "rules_version_id": rules.rules_version_id, "version": rules.version,
            "content_digest": position_rules_content_digest(rules),
            "rules_version": _rules_version_payload(rules),
        },
    }}
    state.put_if_absent(
        owner="Position", state_type="position_opportunity_v1217",
        state_id=opportunity.evaluation.position_decision_id, payload=source_state,
    )
    command = PositionConstructionCommand(
        event_id="construction-event-v1217", occurred_at=NOW,
        construction_result_id="construction-result-v1217", position_plan_id="plan-v1217",
        tranche_id="tranche-v1217", order_spec_id="spec-v1217",
        capital_grant=_build_v6_grant(opportunity.initial_decision),
        position_opportunity_state=source_state,
    )
    workflow = position_construction_workflow.PositionConstructionWorkflow(object())
    result, inserted = workflow.evaluate_and_record(command, allow_v1217=True)
    assert inserted and result.status == "CONSTRUCTED"
    assert recorded["construction"]["position_construction_result"]["contract_version"] == 6
    assert recorded["spec"]["order_spec"]["direction"] == "LONG"


def test_v1217_lineage_binds_all_owner_identities_before_lifecycle(monkeypatch):
    result = evaluate_research_v1217_decision(
        situation_request=_request(), position_rules=_rules(), direction_policy=_TestPolicy("LONG"),
        portfolio_state=portfolio_state(), portfolio_policy=policy_for(),
        venue_facts=venue_facts(), observed_at=NOW,
    )
    assert result.opportunity and result.grant and result.grant.capital_grant and result.construction
    assert result.construction.order_spec
    booking = evaluate_current_portfolio_booking(
        booking_id="booking-lineage", authorization_id="auth-lineage",
        capital_grant=result.grant.capital_grant.to_payload(),
        construction_result=result.construction.construction_result,
        portfolio_state=portfolio_state(), policy=booking_policy(), authorized_at=NOW,
        allow_v1217=True,
    )
    assert booking.submit_authorized
    state = _State()
    spec = result.construction.order_spec["order_spec"]
    state.put_if_absent(
        owner="SET", state_type="SET_V1217_SITUATION", state_id=spec["set_result_id"],
        payload={"set_v1217_situation": {
            "handoff": result.situation.handoff, "source_evidence_digest": _request().source_evidence_digest,
        }},
    )
    opportunity = result.opportunity
    state.put_if_absent(
        owner="Position", state_type="position_opportunity_v1217", state_id=spec["position_decision_id"],
        payload={"position_opportunity_state": {
            "decision": opportunity.initial_decision["position_decision"],
            "source_configuration": {"content_digest": position_rules_content_digest(_rules())},
            "source_contracts": {"market_handoff": opportunity.market_handoff},
        }},
    )
    state.put_if_absent(
        owner="Portfolio", state_type="portfolio_grant_decision", state_id=spec["position_decision_id"],
        payload={"portfolio_grant_decision": {
            "approved_decision": opportunity.initial_decision,
            "capital_grant": result.grant.capital_grant.to_payload(),
            "v1217_configuration_binding": {
                "configuration_id": "portfolio-test", "configuration_version": "v1",
                "configuration_content_digest": "c" * 64,
            },
        }},
    )
    pin = build_position_config_pin(
        position_decision_id=spec["position_decision_id"],
        market_handoff=opportunity.market_handoff, rules_version=_rules(),
        pinned_at=NOW, allow_v1217=True,
    )
    monkeypatch.setattr(v1217_order_lineage, "OwnerStateStore", lambda _: state)
    monkeypatch.setattr(
        v1217_order_lineage, "PositionConfigPinStore",
        lambda _: SimpleNamespace(get_by_position_decision_id=lambda **kwargs: SimpleNamespace(pin=pin)),
    )
    lineage_store = v1217_order_lineage.V1217OrderLineageStore(object())
    first, inserted = lineage_store.record(
        construction_result=result.construction.construction_result,
        order_spec=result.construction.order_spec,
        submit_authorized=booking.submit_authorized.to_payload(),
    )
    second, inserted_again = lineage_store.record(
        construction_result=result.construction.construction_result,
        order_spec=result.construction.order_spec,
        submit_authorized=booking.submit_authorized.to_payload(),
    )
    assert inserted and not inserted_again and first == second
    assert first["v1217_order_lineage"]["set_result_id"] == result.situation.set_result_id
