from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from triggertrade.execution.canonical_port import (
    AcceptanceProof,
    EntryStatus,
    ExecutionRole,
    OrderExecution,
    OrderObservation,
    OrderPresence,
)
from triggertrade.lifecycle_tranche_ledger import (
    TrancheLedger,
    apply_observation,
    late_order_found,
    request_cancel,
)


NOW = datetime(2026, 9, 21, 9, 0, tzinfo=UTC)
IDENTITY = {
    name: f"{name}-1"
    for name in (
        "tranche_id", "order_spec_id", "set_result_id", "authorization_id", "capital_grant_id",
        "position_plan_id", "decision_cycle_id", "position_decision_id", "construction_result_id",
    )
} | {"symbol": "SOLUSDT"}
PROOF = AcceptanceProof(NOW, "endpoint", "order-1", "acceptedTime", "1", "PROFILE_V1", "evidence-1")


def _fill(number: int, quantity: str, *, role: ExecutionRole = ExecutionRole.ENTRY, price: str = "99", minute: int = 1):
    return OrderExecution(
        f"exec-{number}", role, Decimal(quantity), Decimal(price), Decimal("0.01"), NOW + timedelta(minutes=minute)
    )


def _seen(*executions, protected: str, minute: int, status=EntryStatus.WORKING, **changes) -> OrderObservation:
    return OrderObservation(
        presence=OrderPresence.FOUND,
        observed_at=NOW + timedelta(minutes=minute),
        exchange_order_id="order-1",
        entry_status=status,
        acceptance=PROOF,
        executions=executions,
        protected_quantity=Decimal(protected),
        financial_facts_complete=True,
        **changes,
    )


def _run(*observations: OrderObservation) -> TrancheLedger:
    ledger = TrancheLedger(
        identity=IDENTITY, client_order_id="client-1", direction="LONG", quantity=Decimal("10"), state="READY_TO_SUBMIT",
        revision=0,
    )
    for observation in observations:
        ledger = apply_observation(ledger, observation).ledger
        assert TrancheLedger.from_payload(ledger.to_payload()) == ledger
    return ledger


FILLED = _seen(_fill(1, "10"), protected="10", minute=1, status=EntryStatus.FILLED)
EXIT = _fill(2, "4", role=ExecutionRole.TAKE_PROFIT, price="102", minute=2)


def test_unprotected_fill_needs_manual_intervention_and_recovers_only_when_protected():
    lost = replace(FILLED, protected_quantity=Decimal("0"))
    ledger = _run(FILLED, replace(lost, observed_at=NOW + timedelta(minutes=2)))
    assert (ledger.state, ledger.reason_code) == ("RECONCILING", "PROTECTION_UNCONFIRMED")

    ledger = apply_observation(ledger, replace(lost, observed_at=NOW + timedelta(minutes=3))).ledger
    assert ledger.state == "MANUAL_INTERVENTION_REQUIRED"

    ledger = apply_observation(ledger, replace(FILLED, observed_at=NOW + timedelta(minutes=4))).ledger
    assert (ledger.state, ledger.reason_code, ledger.protection_unconfirmed_since) == ("OPEN", None, None)


def test_rest_of_a_partly_closed_position_must_stay_protected():
    partly = _seen(_fill(1, "10"), EXIT, protected="6", minute=2, status=EntryStatus.FILLED)
    lost = replace(partly, protected_quantity=Decimal("0"))
    ledger = _run(FILLED, partly)
    assert (ledger.state, ledger.exposure) == ("CLOSE_PENDING", Decimal("6"))
    basis = ledger.close_basis

    ledger = apply_observation(ledger, replace(lost, observed_at=NOW + timedelta(minutes=3))).ledger
    assert ledger.state == "RECONCILING"
    ledger = apply_observation(ledger, replace(lost, observed_at=NOW + timedelta(minutes=4))).ledger
    assert ledger.state == "MANUAL_INTERVENTION_REQUIRED"
    assert ledger.close_basis == basis

    ledger = apply_observation(ledger, replace(partly, observed_at=NOW + timedelta(minutes=5))).ledger
    assert ledger.state == "CLOSE_PENDING"
    rest = _fill(3, "6", role=ExecutionRole.STOP_LOSS, price="98", minute=6)
    closed = _seen(
        _fill(1, "10"), EXIT, rest, protected="0", minute=6, status=EntryStatus.FILLED, protection_terminal=True
    )
    step = apply_observation(ledger, closed)
    assert step.ledger.state == "CLOSED"
    result = step.events[-1].payload["order_event"]["financial_result"]
    # 4 * 3 - 6 * 1 = 6 gross, three fees of 0.01.
    assert Decimal(result["gross_realized_trading_result"]) == Decimal("6")
    assert Decimal(result["net_realized_result"]) == Decimal("5.97")


def test_new_fill_and_cancel_request_do_not_hide_missing_protection():
    part = _seen(_fill(1, "4"), protected="0", minute=1)
    ledger = _run(part, replace(part, observed_at=NOW + timedelta(minutes=3)))
    assert ledger.state == "MANUAL_INTERVENTION_REQUIRED"

    step = request_cancel(ledger, request_id="cancel-1", cause="CONDITION", at=NOW + timedelta(minutes=3))
    assert step.ledger.cancel_request is not None
    assert not step.events

    more = _seen(_fill(1, "4"), _fill(2, "1", minute=4), protected="0", minute=4)
    step = apply_observation(step.ledger, more)
    assert {event.payload["order_event"]["lifecycle_state"] for event in step.events} == {
        "MANUAL_INTERVENTION_REQUIRED"
    }
    protected = apply_observation(step.ledger, replace(more, protected_quantity=Decimal("5")))
    assert protected.ledger.state == "CANCEL_PENDING"


def test_accepted_order_that_is_found_again_leaves_reconciling():
    working = _seen(protected="0", minute=0)
    missing = OrderObservation(presence=OrderPresence.ABSENT, observed_at=NOW + timedelta(minutes=1))
    ledger = _run(working, missing)
    assert (ledger.state, ledger.reason_code) == ("RECONCILING", "ACCEPTED_ORDER_MISSING")
    ledger = apply_observation(ledger, replace(working, observed_at=NOW + timedelta(minutes=2))).ledger
    assert (ledger.state, ledger.reason_code) == ("PENDING_ENTRY", None)


@pytest.mark.parametrize("protected", ["0", "5.9"])
def test_partial_protection_is_not_protection(protected):
    ledger = _run(replace(FILLED, protected_quantity=Decimal(protected)))
    assert ledger.state == "RECONCILING"


@pytest.mark.parametrize("order_id", [None, "order-1"])
def test_rejected_order_is_not_a_late_live_order(order_id):
    rejected = replace(_seen(protected="0", minute=1, status=EntryStatus.REJECTED), exchange_order_id=order_id)
    ledger = _run(rejected)
    assert ledger.state == "SUBMISSION_FAILED"
    step = late_order_found(ledger, rejected)
    assert (step.ledger, step.events) == (ledger, [])
