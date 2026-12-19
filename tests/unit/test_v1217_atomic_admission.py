"""Bounded fail-closed checks; PostgreSQL transaction tests are separate."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from triggertrade.canonical_json import canonical_json_digest
from triggertrade.persistence.postgres import OwnerStateRecord
from triggertrade.persistence.v1217_atomic_admission import V1217AdmissionError, V1217AtomicAdmissionStore
from triggertrade.persistence.v1217_hold_store import V1217HoldError, V1217HoldStore
from triggertrade.persistence.lifecycle_submission_store import LifecycleSubmissionConflict, LifecycleSubmissionStore


class _Lookup:
    def __init__(self, value):
        self.value = value

    def get_by_order_spec_id(self, **_):
        return self.value

    def get_by_construction_result_id(self, **_):
        return self.value

    def get(self, **_):
        return self.value


def _admission_fixture(*, booking_status="AUTHORIZED", authorization=True):
    store = V1217AtomicAdmissionStore.__new__(V1217AtomicAdmissionStore)
    auth_payload = {"submit_authorized": {"authorization_id": "auth"}}
    spec_payload = {"order_spec": {"order_spec_id": "spec"}}
    spec = SimpleNamespace(
        set_result_id="set", decision_cycle_id="cycle", construction_result_id="construction",
        payload=spec_payload, payload_digest="spec-digest",
    )
    construction = SimpleNamespace(payload={"position_construction_result": {}}, order_spec_digest="spec-digest")
    auth = SimpleNamespace(authorization_id="auth", payload=auth_payload, payload_digest=canonical_json_digest(auth_payload))
    booking = SimpleNamespace(payload={"portfolio_current_booking_workflow": {"booking": {
        "status": booking_status, "authorization_id": "auth", "submit_authorized": auth_payload,
    }}})
    events = []
    store._specs = _Lookup(spec)
    store._constructions = _Lookup(construction)
    store._authorizations = _Lookup(auth if authorization else None)
    class _States(_Lookup):
        def put_if_absent(self, **kwargs):
            return SimpleNamespace(payload_digest=canonical_json_digest(kwargs["payload"])), True
    store._state = _States(booking)
    store._messages = SimpleNamespace(lock_frontier_head=lambda **_: events.append("situation-lock"))
    store._lineage = SimpleNamespace(record=lambda **_: ({"v1217_order_lineage": {
        "set_configuration": {"set_id": "set-config", "set_version": "v1", "configuration_content_digest": "a" * 64},
        "position_configuration": {"id": "rules", "version": "v1", "content_digest": "b" * 64},
        "portfolio_configuration": {"configuration_id": "portfolio", "configuration_version": "v1", "configuration_content_digest": "c" * 64},
    }}, True))
    store._require_governed = lambda *args: events.append("governed:" + args[0])
    store._require_current_situation = lambda *args: events.append("current-situation")
    store._holds = SimpleNamespace(consume=lambda **_: events.append("hold-consumed"))
    store._starts = SimpleNamespace(get_by_order_spec_id=lambda **_: None, accept=lambda **_: ("start", True))
    store._submissions = SimpleNamespace(prepare=lambda **_: ("submission", True))
    return store, events


def test_admission_checks_governance_situation_and_hold_before_lifecycle():
    store, events = _admission_fixture()
    result = store.admit(order_spec_id="spec", start_gate_id="gate", submission_intent_id="intent")
    assert result.inserted and result.start_gate == "start" and result.submission == "submission"
    assert events == ["situation-lock", "governed:SET", "governed:Position", "governed:Portfolio", "current-situation", "hold-consumed"]


def test_repeated_admission_joins_persisted_intent_without_new_checks():
    store, events = _admission_fixture()
    prior_start = SimpleNamespace(start_gate_id="gate", order_spec_digest="spec-digest")
    prior_submission = SimpleNamespace(submission_intent_id="intent", order_spec_id="spec")
    store._starts.get_by_order_spec_id = lambda **_: prior_start
    store._submissions.get_by_start_gate_id = lambda **_: prior_submission
    store._state = SimpleNamespace(get=lambda **_: SimpleNamespace(payload={
        "v1217_order_lineage": {},
        "v1217_admission_proof": {"start_gate_id": "gate", "submission_intent_id": "intent"},
    }))
    result = store.admit(order_spec_id="spec", start_gate_id="gate", submission_intent_id="intent")
    assert not result.inserted and result.submission is prior_submission
    assert events == ["situation-lock"]


@pytest.mark.parametrize("status,authorized", [("BLOCKED", True), ("AUTHORIZED", False)])
def test_admission_rejects_unbooked_or_missing_portfolio_hold(status, authorized):
    store, _ = _admission_fixture(booking_status=status, authorization=authorized)
    with pytest.raises(V1217AdmissionError):
        store.admit(order_spec_id="spec", start_gate_id="gate", submission_intent_id="intent")


def _hold_record(status, *, expiry=None, consumed=None):
    body = {"authorization_id": "auth", "order_spec_id": "spec", "status": status,
            "expires_at": expiry, "consumed_order_spec_id": consumed}
    return OwnerStateRecord("Portfolio", "V1217_HOLD_STATUS", "auth", 1, {"v1217_hold": body}, canonical_json_digest({"v1217_hold": body}))


def test_hold_consumption_is_idempotent_only_for_same_order():
    hold = V1217HoldStore.__new__(V1217HoldStore)
    hold._locked = lambda _: _hold_record("CONSUMED", consumed="spec")
    hold.consume(authorization_id="auth", order_spec_id="spec")
    with pytest.raises(V1217HoldError):
        hold.consume(authorization_id="auth", order_spec_id="other")


def test_revoked_hold_fails_closed():
    hold = V1217HoldStore.__new__(V1217HoldStore)
    hold._locked = lambda _: _hold_record("REVOKED")
    with pytest.raises(V1217HoldError):
        hold.consume(authorization_id="auth", order_spec_id="spec")


def test_expired_hold_fails_closed():
    hold = V1217HoldStore.__new__(V1217HoldStore)
    hold._locked = lambda _: _hold_record("ACTIVE", expiry="2020-01-01T00:00:00Z")
    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def execute(self, *_): pass
        def fetchone(self): return (datetime.now(timezone.utc),)
    hold._connection = SimpleNamespace(cursor=Cursor)
    with pytest.raises(V1217HoldError, match="expired"):
        hold.consume(authorization_id="auth", order_spec_id="spec")


def test_v1217_dispatch_requires_explicit_version_route():
    submissions = LifecycleSubmissionStore.__new__(LifecycleSubmissionStore)
    submissions._get_required = lambda _: SimpleNamespace(order_spec_id="spec", set_result_id="set", decision_cycle_id="cycle", position_decision_id="position")
    submissions._observations = SimpleNamespace(get=lambda **_: SimpleNamespace(payload={"v1217_order_lineage": {}}))
    with pytest.raises(LifecycleSubmissionConflict, match="explicit version routing"):
        submissions.mark_submitting(
            submission_intent_id="intent", dispatch_cutpoint_id="cutpoint",
            started_at="2026-10-29T00:00:00Z",
        )
