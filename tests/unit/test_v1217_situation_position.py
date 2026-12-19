"""Bounded synthetic checks for the explicit v1.2.17 path."""

from __future__ import annotations

from dataclasses import replace
from fractions import Fraction

import pytest

from triggertrade.contracts import ContractError, parse_contract
from triggertrade.contracts.v1217 import V1217ContractError, validate_approve_reject_v6_initial, validate_market_handoff_v5
from triggertrade.contracts.v1217 import deserialize_v1217_contract, parse_v1217_contract, serialize_v1217_contract
from triggertrade.position_rules.v1217 import DirectionPolicyDecision, _price_for_context, construct_position_v1217, evaluate_position_v1217
from triggertrade.position_rules.formulas import PositionPriceResult, PositionResultStatus, ReferenceLevel
from triggertrade.position_rules.construction import PositionConstructionEvaluationError, _validate_identity
from triggertrade.portfolio_grants import PortfolioGrantError, validate_approved_initial_decision
from triggertrade.set_engine.situation_v1217 import SetSituationV1217Request, resolve_set_situation_v1217
from tests.unit.test_capital_grants import accounting_policy, build_grant, relevant_limits, venue_facts
from triggertrade.capital_grants import build_capital_and_limits_grant
from tests.unit.test_position_opportunity_b7a import rules_version
from tests.unit.test_portfolio_grants_b8b import policy_for, portfolio_state
from triggertrade.research_v2_canonical_v1217 import evaluate_research_v1217_decision
from triggertrade.portfolio_current_booking import evaluate_current_portfolio_booking
from triggertrade.lifecycle_start_gate import match_lifecycle_start_gate
from tests.unit.test_portfolio_current_booking_b8c import policy as booking_policy


NOW = "2026-09-15T10:00:00Z"
DIGEST = "a" * 64


def _level(name: str, kind: str, price: str, relative: str) -> dict[str, object]:
    return {
        "level_id": name,
        "level_type": kind,
        "price": price,
        "timeframe": "15m",
        "formed_at": NOW,
        "confirmed_at": NOW,
        "available_at": NOW,
        "source_metric": "swing",
        "age_seconds": 0,
        "relative_position": relative,
    }


def _context() -> dict[str, object]:
    return {"set_family": "GENERIC", "thesis_reference_policy": "NONE", "thesis_reference_level_id": None, "origin_binding": None}


def _request() -> SetSituationV1217Request:
    return SetSituationV1217Request(
        formation_epoch_id="epoch-1",
        formation_result="TRUE",
        evaluation_event_ids=("event-1",),
        source_evidence_digest=DIGEST,
        set_provenance={
            "set_id": "synthetic-set", "set_version": "test-1", "core_set_id": "core-1",
            "set_family": "GENERIC", "configuration_content_digest": DIGEST,
        },
        snapshot={
            "matched_at": NOW, "market_snapshot_at": NOW, "market_snapshot_id": "snapshot-1",
            "set_match_reference_price": "102", "reference_price_basis": "LAST_TRADED_PRICE",
            "reference_price_observed_at": NOW, "reference_price_source": "synthetic-last-trade",
        },
        matched_constituents=[{
            "core_set_constituent_id": "slot-1", "trigger_id": "trigger-1", "trigger_version": "test-1",
            "trigger_occurrence_id": "occurrence-1", "qualified_condition_id": "condition-1",
            "qualified_at": NOW, "evidence_available_at": NOW, "evidence_digest": DIGEST,
            "metric_ids": ["return5"], "reference_level_ids": [],
        }],
        metric_observations=[{
            "metric_id": "return5", "metric_version": "test-1", "timeframe": "5m", "value": "0.4",
            "observed_at": NOW, "available_at": NOW, "source_ref": "synthetic-candles", "evidence_digest": DIGEST,
        }],
        instrument={"tick_size": "0.1", "metadata_revision": "instrument-1", "metadata_as_of": NOW},
        volatility={"atr_15m": "10", "atr_pct_15m": "0.1"},
        reference_geometry={"levels": [
            _level("low-entry", "SWING_LOW_15M", "100", "BELOW_REFERENCE"),
            _level("low-stop", "SWING_LOW_15M", "98", "BELOW_REFERENCE"),
            _level("low-target", "SWING_LOW_15M", "96", "BELOW_REFERENCE"),
            _level("high-entry", "SWING_HIGH_15M", "104", "ABOVE_REFERENCE"),
            _level("high-stop", "SWING_HIGH_15M", "106", "ABOVE_REFERENCE"),
            _level("high-target", "SWING_HIGH_15M", "110", "ABOVE_REFERENCE"),
        ]},
        entry_context=_context(), sl_context=_context(), tp_context=_context(),
        situation_validity={
            "valid_at_match": True, "expires_at": None,
            "frozen_condition_record_id": "condition-record-1", "invalidation_policy_id": "invalidation-1",
        },
        symbol="BTCUSDT", created_at=NOW,
    )


class _TestPolicy:
    policy_id = "synthetic-test-only"
    version = "1"
    content_digest = "b" * 64

    def __init__(self, side: str, support: tuple[str, ...] = ("condition-1",)) -> None:
        self.side = side
        self.support = support

    def decide(self, handoff):
        return DirectionPolicyDecision(self.side, self.support, "TEST_ONLY")


def _rules():
    original = rules_version()
    metadata = dict(original.draft.metadata or {})
    metadata.update({
        "v1217_direction_policy_id": _TestPolicy.policy_id,
        "v1217_direction_policy_version": _TestPolicy.version,
        "v1217_direction_policy_content_digest": _TestPolicy.content_digest,
    })
    return replace(original, draft=replace(original.draft, metadata=metadata))


def _build_v6_grant(decision):
    return build_capital_and_limits_grant(
        capital_grant_id="grant-v1217-test", approved_decision=decision,
        created_at=NOW, as_of=NOW, portfolio_state_revision=4,
        requested_capital_per_tranche="250.366666666666", minimum_tranche_capital="10",
        remaining_coin_capital="500", remaining_global_capital="1000",
        remaining_coin_slots=2, remaining_global_slots=4,
        relevant_portfolio_limits=relevant_limits(), accounting_policy=accounting_policy(),
        venue_facts=venue_facts(), allow_v1217=True,
    ).to_payload()


def _handoff() -> dict[str, object]:
    result = resolve_set_situation_v1217(_request())
    assert result.status == "MATCHED" and result.handoff is not None
    return result.handoff


def test_v5_is_side_free_and_deterministic_and_v4_is_isolated():
    first = _handoff()
    second = _handoff()
    assert first == second
    assert "direction" not in first["market_handoff"]["snapshot"]
    assert validate_market_handoff_v5(first) == first
    with pytest.raises(ContractError):
        parse_contract("MARKET_HANDOFF", first, definition="MARKET_HANDOFF")
    with pytest.raises(ContractError):
        parse_contract("MARKET_HANDOFF", first, version=4, definition="MARKET_HANDOFF")
    assert resolve_set_situation_v1217(replace(_request(), formation_result="FALSE")).handoff is None
    changed = replace(_request(), symbol="ETHUSDT")
    assert resolve_set_situation_v1217(changed).decision_cycle_id != resolve_set_situation_v1217(_request()).decision_cycle_id
    assert deserialize_v1217_contract("MARKET_HANDOFF", serialize_v1217_contract("MARKET_HANDOFF", first)).version == 5
    assert parse_v1217_contract("MARKET_HANDOFF", first).version == 5
    with pytest.raises(V1217ContractError):
        deserialize_v1217_contract("MARKET_HANDOFF", '{"market_handoff":{},"market_handoff":{}}')


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_position_owns_explicit_synthetic_side_and_prices(side: str):
    result = evaluate_position_v1217(
        market_handoff=_handoff(), rules_version=_rules(), occurred_at=NOW,
        direction_policy=_TestPolicy(side),
    )
    decision = result.initial_decision["position_decision"]
    assert decision["decision"] == "APPROVE"
    assert decision["direction_decision"] == side
    assert result.evaluation.entry.price is not None
    assert result.evaluation.stop.price is not None
    assert result.evaluation.take_profit.price is not None
    if side == "LONG":
        assert result.evaluation.stop.price < result.evaluation.entry.price < result.evaluation.take_profit.price
    else:
        assert result.evaluation.take_profit.price < result.evaluation.entry.price < result.evaluation.stop.price
    assert result == evaluate_position_v1217(
        market_handoff=_handoff(), rules_version=_rules(), occurred_at=NOW,
        direction_policy=_TestPolicy(side),
    )


def test_missing_policy_and_unqualified_support_fail_closed():
    missing = evaluate_position_v1217(
        market_handoff=_handoff(), rules_version=_rules(), occurred_at=NOW, direction_policy=None,
    )
    body = missing.initial_decision["position_decision"]
    assert body["decision"] == "REJECT" and body["direction_decision"] == "NO_TRADE"
    assert body["direction_policy_id"] is None
    unsupported = evaluate_position_v1217(
        market_handoff=_handoff(), rules_version=_rules(), occurred_at=NOW,
        direction_policy=_TestPolicy("SHORT", support=("never-qualified",)),
    )
    assert unsupported.initial_decision["position_decision"]["reason_code"] == "SIDE_SUPPORT_NOT_QUALIFIED"
    assert unsupported.initial_decision["position_decision"]["direction_decision"] == "NO_TRADE"


def test_v5_rejects_hidden_side_stale_metric_and_invalid_context():
    with_side = _handoff()
    with_side["market_handoff"]["snapshot"]["direction"] = "LONG"
    with pytest.raises(V1217ContractError):
        validate_market_handoff_v5(with_side)
    stale = _handoff()
    stale["market_handoff"]["metric_observations"][0]["available_at"] = "2026-09-15T10:01:00Z"
    with pytest.raises(V1217ContractError):
        validate_market_handoff_v5(stale)
    invalid_context = _handoff()
    invalid_context["market_handoff"]["entry_context"]["thesis_reference_policy"] = "REQUIRED"
    with pytest.raises(V1217ContractError):
        validate_market_handoff_v5(invalid_context)
    false_relative = _handoff()
    false_relative["market_handoff"]["reference_geometry"]["levels"][0]["relative_position"] = "ABOVE_REFERENCE"
    with pytest.raises(V1217ContractError):
        validate_market_handoff_v5(false_relative)
    early_availability = _handoff()
    early_availability["market_handoff"]["reference_geometry"]["levels"][0]["available_at"] = "2026-09-15T09:59:00Z"
    early_availability["market_handoff"]["reference_geometry"]["levels"][0]["age_seconds"] = 60
    with pytest.raises(V1217ContractError):
        validate_market_handoff_v5(early_availability)


def test_v6_rejects_old_set_direction_and_rejected_trade_side():
    body = evaluate_position_v1217(
        market_handoff=_handoff(), rules_version=_rules(), occurred_at=NOW, direction_policy=None,
    ).initial_decision
    body["position_decision"]["opportunity_checks"]["set_direction"] = "PASS"
    with pytest.raises(V1217ContractError):
        validate_approve_reject_v6_initial(body)
    body["position_decision"]["opportunity_checks"].pop("set_direction")
    body["position_decision"]["direction_decision"] = "LONG"
    with pytest.raises(V1217ContractError):
        validate_approve_reject_v6_initial(body)


def test_v6_approval_uses_existing_portfolio_grant_and_position_sizing():
    opportunity = evaluate_position_v1217(
        market_handoff=_handoff(), rules_version=_rules(), occurred_at=NOW,
        direction_policy=_TestPolicy("LONG"),
    )
    with pytest.raises(PortfolioGrantError, match="not active"):
        validate_approved_initial_decision(opportunity.initial_decision)
    grant = _build_v6_grant(opportunity.initial_decision)
    result = construct_position_v1217(
        opportunity=opportunity, rules_version=_rules(), capital_grant=grant,
        event_id="construction-v1217-1", occurred_at=NOW,
        construction_result_id="construction-result-v1217-1",
        position_plan_id="position-plan-v1217-1", tranche_id="tranche-v1217-1",
        order_spec_id="order-spec-v1217-1",
    )
    assert result.status == "CONSTRUCTED"
    assert result.construction_result["position_construction_result"]["contract_version"] == 6
    assert result.order_spec is not None
    assert result.order_spec["order_spec"]["direction"] == "LONG"
    assert result.order_spec["order_spec"]["provenance"]["set_version"] == "test-1"
    assert result.order_spec["order_spec"]["entry"]["quantity"] == result.sizing["final_qty"]


def test_no_trade_cannot_receive_grant_or_construct():
    opportunity = evaluate_position_v1217(
        market_handoff=_handoff(), rules_version=_rules(), occurred_at=NOW,
        direction_policy=None,
    )
    with pytest.raises(Exception):
        build_grant(opportunity.initial_decision)
    with pytest.raises(ValueError, match="NO_TRADE"):
        construct_position_v1217(
            opportunity=opportunity, rules_version=_rules(), capital_grant=build_grant(),
            event_id="construction-v1217-2", occurred_at=NOW,
            construction_result_id="construction-result-v1217-2",
            position_plan_id="position-plan-v1217-2", tranche_id="tranche-v1217-2",
            order_spec_id="order-spec-v1217-2",
        )


def test_v6_shared_construction_rejects_tampered_evaluation_side():
    ids = {"position_decision_id": "pd", "decision_cycle_id": "dc", "set_result_id": "sr", "symbol": "BTCUSDT"}
    with pytest.raises(PositionConstructionEvaluationError, match="DIRECTION_IDENTITY_INVALID"):
        _validate_identity(
            grant=ids,
            decision={**ids, "contract_version": 6, "direction_decision": "LONG"},
            evaluation={**ids, "direction": "SHORT"},
        )


def test_policy_must_match_position_configuration_and_handoff_is_frozen():
    unbound = evaluate_position_v1217(
        market_handoff=_handoff(), rules_version=rules_version(), occurred_at=NOW,
        direction_policy=_TestPolicy("LONG"),
    )
    assert unbound.initial_decision["position_decision"]["direction_decision"] == "NO_TRADE"
    approved = evaluate_position_v1217(
        market_handoff=_handoff(), rules_version=_rules(), occurred_at=NOW,
        direction_policy=_TestPolicy("LONG"),
    )
    approved.market_handoff["market_handoff"]["metric_observations"][0]["value"] = "0.5"
    with pytest.raises(ValueError, match="differs"):
        construct_position_v1217(
            opportunity=approved, rules_version=_rules(), capital_grant=_build_v6_grant(approved.initial_decision),
            event_id="tampered-event", occurred_at=NOW, construction_result_id="tampered-result",
            position_plan_id="tampered-plan", tranche_id="tampered-tranche", order_spec_id="tampered-spec",
        )


def test_policy_callback_cannot_mutate_validated_market_facts():
    class _MutatingPolicy(_TestPolicy):
        def decide(self, handoff):
            handoff["snapshot"]["set_match_reference_price"] = "999999"
            handoff["matched_constituents"].clear()
            return DirectionPolicyDecision("LONG", ("condition-1",), "TEST_ONLY")

    baseline = evaluate_position_v1217(
        market_handoff=_handoff(), rules_version=_rules(), occurred_at=NOW,
        direction_policy=_TestPolicy("LONG"),
    )
    result = evaluate_position_v1217(
        market_handoff=_handoff(), rules_version=_rules(), occurred_at=NOW,
        direction_policy=_MutatingPolicy("LONG"),
    )
    assert result.initial_decision["position_decision"]["decision"] == "APPROVE"
    assert result.evaluation.entry.price == baseline.evaluation.entry.price
    assert result.market_handoff["market_handoff"]["snapshot"]["set_match_reference_price"] == "102"


def test_fixed_stop_mode_does_not_require_market_structure_selection():
    request = _request()
    constituent = dict(request.matched_constituents[0])
    constituent["reference_level_ids"] = ["low-stop"]
    binding = {
        "binding_id": "binding-stop", "role_id": "sl", "core_set_id": "core-1",
        "core_set_constituent_id": "slot-1", "trigger_id": "trigger-1",
        "trigger_version": "test-1", "trigger_occurrence_id": "occurrence-1",
        "reference_key": "low-stop", "indicator_id": "swing", "timeframe": "15m",
        "level_id": "low-stop",
    }
    context = {"set_family": "GENERIC", "thesis_reference_policy": "PREFERRED",
               "thesis_reference_level_id": "low-stop", "origin_binding": binding}
    request = replace(request, matched_constituents=[constituent], sl_context=context)
    situation = resolve_set_situation_v1217(request)
    assert situation.handoff is not None
    result = evaluate_position_v1217(
        market_handoff=situation.handoff, rules_version=_rules(), occurred_at=NOW,
        direction_policy=_TestPolicy("LONG"),
    )
    assert result.initial_decision["position_decision"]["direction_decision"] == "LONG"
    assert result.evaluation.stop.usable
    assert result.evaluation.stop.reference is None


def test_preferred_bound_level_may_fall_back_after_calculation_ineligibility():
    preferred = ReferenceLevel.from_payload(_level("preferred", "SWING_LOW_15M", "90", "BELOW_REFERENCE"))
    alternative = ReferenceLevel.from_payload(_level("alternative", "SWING_LOW_15M", "91", "BELOW_REFERENCE"))
    seen = []

    def calculate(candidates):
        seen.append(tuple(level.level_id for level in candidates))
        if candidates[0].level_id == "preferred":
            return PositionPriceResult("F-009", PositionResultStatus.UNAVAILABLE, "NO_ELIGIBLE_REFERENCE")
        return PositionPriceResult("F-009", PositionResultStatus.AVAILABLE, "AVAILABLE", price=Fraction(91), reference=alternative)

    result = _price_for_context(
        context={"thesis_reference_policy": "PREFERRED", "thesis_reference_level_id": "preferred"},
        levels=(preferred, alternative), calculate=calculate,
    )
    assert result.usable and result.reference is alternative
    assert seen == [("preferred",), ("alternative",)]


def test_preferred_rounding_failure_does_not_retry_another_reference():
    preferred = ReferenceLevel.from_payload(_level("preferred", "SWING_LOW_15M", "90", "BELOW_REFERENCE"))
    alternative = ReferenceLevel.from_payload(_level("alternative", "SWING_LOW_15M", "91", "BELOW_REFERENCE"))
    seen = []

    def calculate(candidates):
        seen.append(tuple(level.level_id for level in candidates))
        return PositionPriceResult("F-008", PositionResultStatus.FAIL, "ENTRY_ROUNDING_ERROR")

    result = _price_for_context(
        context={"thesis_reference_policy": "PREFERRED", "thesis_reference_level_id": "preferred"},
        levels=(preferred, alternative), calculate=calculate,
    )
    assert result.reason_code == "ENTRY_ROUNDING_ERROR"
    assert seen == [("preferred",)]


def test_research_composition_stops_before_grant_without_position_policy():
    result = evaluate_research_v1217_decision(
        situation_request=_request(), position_rules=_rules(), direction_policy=None,
        portfolio_state=portfolio_state(), portfolio_policy=policy_for(),
        venue_facts=venue_facts(), observed_at=NOW,
    )
    assert result.status == "NO_TRADE"
    assert result.grant is None and result.construction is None


def test_research_composition_uses_position_and_portfolio_without_replay():
    result = evaluate_research_v1217_decision(
        situation_request=_request(), position_rules=_rules(), direction_policy=_TestPolicy("LONG"),
        portfolio_state=portfolio_state(), portfolio_policy=policy_for(),
        venue_facts=venue_facts(), observed_at=NOW,
    )
    assert result.status == "CONSTRUCTED"
    assert result.construction is not None and result.construction.order_spec is not None
    assert result.construction.order_spec["order_spec"]["direction"] == "LONG"


def test_v1217_synthetic_path_reaches_lifecycle_gate_without_submission():
    result = evaluate_research_v1217_decision(
        situation_request=_request(), position_rules=_rules(), direction_policy=_TestPolicy("SHORT"),
        portfolio_state=portfolio_state(), portfolio_policy=policy_for(),
        venue_facts=venue_facts(), observed_at=NOW,
    )
    assert result.status == "CONSTRUCTED" and result.grant is not None and result.construction is not None
    assert result.construction.order_spec is not None
    booking = evaluate_current_portfolio_booking(
        booking_id="booking-v1217-test", authorization_id="auth-v1217-test",
        capital_grant=result.grant.capital_grant.to_payload(),
        construction_result=result.construction.construction_result,
        portfolio_state=portfolio_state(), policy=booking_policy(), authorized_at=NOW,
        allow_v1217=True,
    )
    assert booking.submit_authorized is not None
    gate = match_lifecycle_start_gate(
        order_spec=result.construction.order_spec,
        submit_authorized=booking.submit_authorized.to_payload(),
    )
    assert gate.direction == "SHORT"
    assert gate.set_result_id == result.situation.set_result_id
