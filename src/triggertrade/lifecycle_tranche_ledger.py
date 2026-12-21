"""Pure state machine of one logical tranche: exchange facts in, Order Events out."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
from typing import Any

from triggertrade.execution.canonical_port import (
    AcceptanceProof,
    EntryStatus,
    ExecutionRole,
    FundingCashflow,
    OrderExecution,
    OrderObservation,
    OrderPresence,
)
from triggertrade.lifecycle_close_authority import close_intent_id_for_tranche
from triggertrade.lifecycle_order_events import LifecycleOrderEvent, build_tranche_order_event
from triggertrade.numeric_policy import canonical_decimal_text
from triggertrade.portfolio_accounting_day import accounting_day_window


PROTECTION_RECHECK_AFTER = timedelta(minutes=1)
TERMINAL_STATES = frozenset({"SUBMISSION_FAILED", "CANCELLED_ZERO_FILL", "CLOSED"})
IDENTITY_FIELDS = (
    "authorization_id",
    "capital_grant_id",
    "decision_cycle_id",
    "set_result_id",
    "position_decision_id",
    "construction_result_id",
    "position_plan_id",
    "tranche_id",
    "order_spec_id",
    "symbol",
)
_BLOCKING_STATES = frozenset({"RECONCILING", "MANUAL_INTERVENTION_REQUIRED"})
_LATE_ORDER = "ORDER_FOUND_AFTER_FAILED_SUBMISSION"
_ZERO = Decimal("0")


class TrancheLedgerConflict(ValueError):
    """Raised when exchange facts contradict facts that were already accepted."""


@dataclass(frozen=True)
class TrancheLedger:
    identity: Mapping[str, str]
    client_order_id: str
    direction: str
    quantity: Decimal
    state: str = "READY_TO_SUBMIT"
    # Revision of the last published Order Event; 0 means nothing was published.
    revision: int = 0
    exchange_order_id: str | None = None
    acceptance: AcceptanceProof | None = None
    entry_terminal: bool = False
    executions: tuple[OrderExecution, ...] = ()
    funding: tuple[FundingCashflow, ...] = ()
    cancel_request: Mapping[str, str] | None = None
    close_intent_id: str | None = None
    close_basis: Decimal | None = None
    protection_unconfirmed_since: datetime | None = None
    reason_code: str | None = None
    # Dispatch attempt that a failed submission belongs to; None when nothing was sent.
    failed_cutpoint_id: str | None = None

    @property
    def tranche_id(self) -> str:
        return self.identity["tranche_id"]

    @property
    def terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    @property
    def filled(self) -> Decimal:
        return _quantity(self.executions, entry=True)

    @property
    def exposure(self) -> Decimal:
        return self.filled - _quantity(self.executions, entry=False)

    @property
    def remaining(self) -> Decimal:
        return _ZERO if self.entry_terminal else self.quantity - self.filled

    @property
    def closing(self) -> bool:
        return self.close_intent_id is not None

    def to_payload(self) -> dict[str, Any]:
        return {
            "lifecycle_tranche": {
                "ledger_version": 1,
                "identity": dict(self.identity),
                "client_order_id": self.client_order_id,
                "direction": self.direction,
                "quantity": _text(self.quantity),
                "state": self.state,
                "revision": self.revision,
                "exchange_order_id": self.exchange_order_id,
                "acceptance": None if self.acceptance is None else _acceptance_payload(self.acceptance),
                "entry_terminal": self.entry_terminal,
                "executions": [_execution_payload(item) for item in self.executions],
                "funding": [_funding_payload(item) for item in self.funding],
                "cancel_request": None if self.cancel_request is None else dict(self.cancel_request),
                "close_intent_id": self.close_intent_id,
                "close_basis": None if self.close_basis is None else _text(self.close_basis),
                "protection_unconfirmed_since": _time_or_none(self.protection_unconfirmed_since),
                "reason_code": self.reason_code,
                "failed_cutpoint_id": self.failed_cutpoint_id,
            }
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> "TrancheLedger":
        body = payload["lifecycle_tranche"]
        acceptance = body["acceptance"]
        since = body["protection_unconfirmed_since"]
        return cls(
            identity=dict(body["identity"]),
            client_order_id=body["client_order_id"],
            direction=body["direction"],
            quantity=Decimal(body["quantity"]),
            state=body["state"],
            revision=body["revision"],
            exchange_order_id=body["exchange_order_id"],
            acceptance=None
            if acceptance is None
            else AcceptanceProof(**{**acceptance, "accepted_at": _parse(acceptance["accepted_at"])}),
            entry_terminal=body["entry_terminal"],
            executions=tuple(
                OrderExecution(
                    execution_id=item["execution_id"],
                    role=ExecutionRole(item["role"]),
                    quantity=Decimal(item["quantity"]),
                    price=Decimal(item["price"]),
                    fee=Decimal(item["fee"]),
                    executed_at=_parse(item["executed_at"]),
                )
                for item in body["executions"]
            ),
            funding=tuple(
                FundingCashflow(
                    cashflow_id=item["cashflow_id"],
                    amount=Decimal(item["amount"]),
                    effective_at=_parse(item["effective_at"]),
                )
                for item in body["funding"]
            ),
            cancel_request=body["cancel_request"],
            close_intent_id=body["close_intent_id"],
            close_basis=None if body["close_basis"] is None else Decimal(body["close_basis"]),
            protection_unconfirmed_since=None if since is None else _parse(since),
            reason_code=body["reason_code"],
            failed_cutpoint_id=body["failed_cutpoint_id"],
        )


@dataclass
class LedgerStep:
    """Ledger after a step plus the events that describe it, oldest first."""

    ledger: TrancheLedger
    events: list[LifecycleOrderEvent] = field(default_factory=list)

    def publish(self, event_type: str, state: str, *, at: datetime, financial_result: dict[str, Any] | None = None) -> None:
        ledger = replace(self.ledger, state=state, revision=self.ledger.revision + 1)
        self.ledger = ledger
        self.events.append(
            build_tranche_order_event(
                identity=ledger.identity,
                event_id=_event_id(ledger),
                event_type=event_type,
                occurred_at=_time(at),
                lifecycle_revision=ledger.revision,
                client_order_link_id=ledger.client_order_id,
                exchange_order_id=ledger.exchange_order_id,
                close_intent_id=ledger.close_intent_id,
                lifecycle_state=state,
                exposure_qty=_text(ledger.exposure),
                cumulative_entry_filled_qty=_text(ledger.filled),
                remaining_entry_qty=_text(ledger.remaining),
                close_intent_active=ledger.closing and state != "CLOSED",
                close_commitment_quantity_basis=None if ledger.close_basis is None else _text(ledger.close_basis),
                entry_terminal=ledger.entry_terminal,
                acceptance=None if ledger.acceptance is None else _acceptance_payload(ledger.acceptance),
                financial_result=financial_result,
            )
        )


def submission_failed(
    ledger: TrancheLedger, *, reason_code: str, at: datetime, rejected: bool, cutpoint_id: str | None = None
) -> LedgerStep:
    """The venue or a hard venue limit proved that the entry does not exist."""

    if ledger.terminal:
        return LedgerStep(ledger)
    if ledger.exchange_order_id is not None or ledger.executions:
        raise TrancheLedgerConflict("an order known to the exchange cannot fail submission")
    step = LedgerStep(
        replace(ledger, entry_terminal=True, reason_code=reason_code, failed_cutpoint_id=cutpoint_id)
    )
    step.publish("SUBMISSION_REJECTED" if rejected else "SUBMISSION_FAILED", "SUBMISSION_FAILED", at=at)
    return step


def late_order_found(ledger: TrancheLedger, observation: OrderObservation) -> LedgerStep:
    """An order appeared after its submission was recorded as failed: supervise it, never trust it."""

    if ledger.state != "SUBMISSION_FAILED" or observation.presence is not OrderPresence.FOUND:
        return LedgerStep(ledger)
    if observation.entry_status is EntryStatus.REJECTED and not observation.executions:
        return LedgerStep(ledger)
    if observation.exchange_order_id is None:
        raise TrancheLedgerConflict("a found order must have an exchange order id")
    step = LedgerStep(
        replace(
            ledger,
            exchange_order_id=observation.exchange_order_id,
            acceptance=observation.acceptance,
            entry_terminal=False,
            reason_code=_LATE_ORDER,
        )
    )
    # This is the acceptance, so Set must start to watch the pending entry as well.
    step.publish("ORDER_ACCEPTED", "MANUAL_INTERVENTION_REQUIRED", at=observation.observed_at)
    return step


def request_cancel(ledger: TrancheLedger, *, request_id: str, cause: str, at: datetime) -> LedgerStep:
    """Record a durable cancel request; only a live entry remainder is affected."""

    if ledger.terminal or ledger.entry_terminal or ledger.cancel_request is not None:
        return LedgerStep(ledger)
    step = LedgerStep(
        replace(ledger, cancel_request={"request_id": request_id, "cause": cause, "requested_at": _time(at)})
    )
    # A cancel request must not hide a state that stops new entries.
    if not ledger.closing and ledger.exchange_order_id is not None and ledger.state not in _BLOCKING_STATES:
        step.publish("EXECUTION_RECONCILED", "CANCEL_PENDING", at=at)
    return step


def apply_observation(ledger: TrancheLedger, observation: OrderObservation) -> LedgerStep:
    step = LedgerStep(ledger)
    at = observation.observed_at
    if ledger.terminal or observation.presence is OrderPresence.UNKNOWN:
        return step
    if observation.presence is OrderPresence.ABSENT:
        if ledger.exchange_order_id is None:
            return submission_failed(ledger, reason_code=observation.reason_code or "ORDER_ABSENT", at=at, rejected=False)
        _reconciling(step, reason_code="ACCEPTED_ORDER_MISSING", at=at)
        return step

    executions, funding = _merged_facts(ledger, observation)
    if ledger.exchange_order_id is None:
        if observation.entry_status is EntryStatus.REJECTED and not executions:
            return submission_failed(ledger, reason_code=observation.reason_code or "REJECTED", at=at, rejected=True)
        if observation.exchange_order_id is None:
            raise TrancheLedgerConflict("a found order must have an exchange order id")
        step.ledger = replace(ledger, exchange_order_id=observation.exchange_order_id, acceptance=observation.acceptance)
        step.publish("ORDER_ACCEPTED", "PENDING_ENTRY", at=at)
    elif observation.exchange_order_id != ledger.exchange_order_id:
        raise TrancheLedgerConflict("exchange order id changed")
    elif ledger.acceptance is None and observation.acceptance is not None:
        # Late proof only enriches the event; the state stays what it was.
        step.ledger = replace(ledger, acceptance=observation.acceptance)
        step.publish("EXECUTION_RECONCILED", ledger.state, at=at)

    _apply_entry(step, observation, executions=executions, at=at)
    _apply_exits(step, executions=executions, at=at)
    step.ledger = replace(step.ledger, funding=funding)
    if step.ledger.closing:
        _try_close(step, observation, at=at)
    if not step.ledger.terminal:
        _check_protection(step, observation, at=at)
    return step


def _apply_entry(
    step: LedgerStep, observation: OrderObservation, *, executions: tuple[OrderExecution, ...], at: datetime
) -> None:
    before = step.ledger
    entries = tuple(item for item in executions if item.role is ExecutionRole.ENTRY)
    exits_known = tuple(item for item in before.executions if item.role is not ExecutionRole.ENTRY)
    after = replace(before, executions=_ordered((*entries, *exits_known)))
    if after.filled > after.quantity:
        raise TrancheLedgerConflict("filled quantity exceeds the approved quantity")
    if before.entry_terminal:
        if after.filled != before.filled:
            raise TrancheLedgerConflict("a terminal entry received another fill")
        return
    full = after.filled == after.quantity
    # A venue may list a cancelled order before its last execution records.
    cancelled = (
        observation.entry_status in {EntryStatus.CANCELLED, EntryStatus.REJECTED}
        and observation.financial_facts_complete
        and not full
    )
    grew = after.filled > before.filled
    step.ledger = replace(after, entry_terminal=full or cancelled)
    if full:
        step.publish("FULL_FILL", _current_state(step.ledger), at=at)
    elif cancelled and after.filled == 0:
        step.publish("CANCELLED_ZERO_FILL", "CANCELLED_ZERO_FILL", at=at)
    elif cancelled:
        step.publish("ENTRY_REMAINDER_CANCELLED", _current_state(step.ledger), at=at)
    elif grew:
        step.publish("PARTIAL_FILL", _current_state(step.ledger), at=at)


def _apply_exits(step: LedgerStep, *, executions: tuple[OrderExecution, ...], at: datetime) -> None:
    before = step.ledger
    after = replace(before, executions=_ordered(executions))
    if after.exposure == before.exposure:
        return
    if after.exposure < 0:
        raise TrancheLedgerConflict("exit quantity exceeds the filled quantity")
    if not before.closing:
        after = replace(
            after,
            close_intent_id=close_intent_id_for_tranche(before.tranche_id),
            close_basis=before.filled + before.remaining,
            cancel_request=before.cancel_request
            if before.entry_terminal or before.cancel_request is not None
            else {"request_id": f"close:{before.tranche_id}", "cause": "TRANCHE_CLOSING", "requested_at": _time(at)},
        )
    if after.exposure == 0:
        after = replace(after, protection_unconfirmed_since=None)
    step.ledger = after
    step.publish("EXECUTION_RECONCILED", _current_state(after), at=at)


def _try_close(step: LedgerStep, observation: OrderObservation, *, at: datetime) -> None:
    ledger = step.ledger
    if (
        ledger.exposure != 0
        or not ledger.entry_terminal
        or not observation.protection_terminal
        or not observation.financial_facts_complete
    ):
        return
    final = _final_closing_execution(ledger.executions)
    step.publish(
        "POSITION_CLOSED_TP" if final.role is ExecutionRole.TAKE_PROFIT else "POSITION_CLOSED_SL",
        "CLOSED",
        at=at,
        financial_result=_financial_result(ledger, final=final, at=at),
    )


def _check_protection(step: LedgerStep, observation: OrderObservation, *, at: datetime) -> None:
    """Every filled unit needs a live stop and target until it is closed (ORDER_LIFECYCLE section 16)."""

    ledger = step.ledger
    if ledger.reason_code == _LATE_ORDER:
        return
    if observation.protected_quantity >= ledger.exposure:
        step.ledger = replace(ledger, protection_unconfirmed_since=None, reason_code=None)
        if ledger.state in _BLOCKING_STATES:
            step.publish("EXECUTION_RECONCILED", _pending_state(step.ledger), at=at)
        return
    if ledger.protection_unconfirmed_since is None:
        ledger = replace(ledger, protection_unconfirmed_since=at)
    step.ledger = ledger
    if at - step.ledger.protection_unconfirmed_since < PROTECTION_RECHECK_AFTER:
        _reconciling(step, reason_code="PROTECTION_UNCONFIRMED", at=at)
    elif ledger.state != "MANUAL_INTERVENTION_REQUIRED":
        step.ledger = replace(step.ledger, reason_code="PROTECTION_UNCONFIRMED")
        step.publish("EXECUTION_RECONCILED", "MANUAL_INTERVENTION_REQUIRED", at=at)


def _reconciling(step: LedgerStep, *, reason_code: str, at: datetime) -> None:
    if step.ledger.state in _BLOCKING_STATES:
        return
    step.ledger = replace(step.ledger, reason_code=reason_code)
    step.publish("EXECUTION_RECONCILED", "RECONCILING", at=at)


def _current_state(ledger: TrancheLedger) -> str:
    """New executions do not lift a blocking state; only confirmed protection does."""

    return ledger.state if ledger.state in _BLOCKING_STATES else _pending_state(ledger)


def _pending_state(ledger: TrancheLedger) -> str:
    if ledger.reason_code == _LATE_ORDER:
        return "MANUAL_INTERVENTION_REQUIRED"
    if ledger.closing:
        return "CLOSE_PENDING"
    if ledger.entry_terminal:
        return "OPEN"
    if ledger.cancel_request is not None:
        return "CANCEL_PENDING"
    return "PARTIALLY_FILLED" if ledger.filled > 0 else "PENDING_ENTRY"


def _merged_facts(
    ledger: TrancheLedger, observation: OrderObservation
) -> tuple[tuple[OrderExecution, ...], tuple[FundingCashflow, ...]]:
    executions = {item.execution_id: item for item in ledger.executions}
    for item in observation.executions:
        if item.quantity <= 0 or item.price <= 0:
            raise TrancheLedgerConflict("execution quantity and price must be positive")
        if executions.setdefault(item.execution_id, item) != item:
            raise TrancheLedgerConflict("execution id was reported with different content")
    funding = {item.cashflow_id: item for item in ledger.funding}
    for item in observation.funding:
        if funding.setdefault(item.cashflow_id, item) != item:
            raise TrancheLedgerConflict("cashflow id was reported with different content")
    return _ordered(executions.values()), tuple(
        sorted(funding.values(), key=lambda item: (item.effective_at, item.cashflow_id))
    )


def _final_closing_execution(executions: tuple[OrderExecution, ...]) -> OrderExecution:
    exits = [item for item in executions if item.role is not ExecutionRole.ENTRY]
    final = exits[-1]
    last_entry = max(item.executed_at for item in executions if item.role is ExecutionRole.ENTRY)
    if final.executed_at < last_entry:
        raise TrancheLedgerConflict("the last exit execution precedes an entry fill")
    return final


def _financial_result(ledger: TrancheLedger, *, final: OrderExecution, at: datetime) -> dict[str, Any]:
    entry_value = sum((i.quantity * i.price for i in ledger.executions if i.role is ExecutionRole.ENTRY), _ZERO)
    exit_value = sum((i.quantity * i.price for i in ledger.executions if i.role is not ExecutionRole.ENTRY), _ZERO)
    gross = exit_value - entry_value if ledger.direction == "LONG" else entry_value - exit_value
    fees = sum((item.fee for item in ledger.executions), _ZERO)
    funding = sum((item.amount for item in ledger.funding), _ZERO)
    start = min(item.executed_at for item in ledger.executions)
    return {
        "result_id": f"result-{sha256(ledger.tranche_id.encode()).hexdigest()[:32]}",
        "result_version": 3,
        "tranche_id": ledger.tranche_id,
        "financial_state": "FINAL",
        "gross_realized_trading_result": _text(gross),
        "actual_fees_rebates": _text(fees),
        "allocated_funding": _text(funding),
        "other_supported_exchange_costs": "0",
        "net_realized_result": _text(gross - fees + funding),
        "currency": "USDT",
        "source_lineage": {
            "execution_ids": [item.execution_id for item in ledger.executions],
            "cashflow_ids": [item.cashflow_id for item in ledger.funding],
            "native_observation_ids": [],
            "final_closing_execution_id": final.execution_id,
        },
        "source_coverage": {
            "status": "COMPLETE",
            "coverage_from": _time(start),
            "coverage_to": _time(at),
            "missing_ranges": [],
            "pagination_complete": True,
            "next_cursor": None,
            "source_watermark_at": _time(at),
            "source_finality_confirmed": True,
            "source_endpoints": ["order-management:financial-facts"],
            "reason_code": None,
        },
        "accounting_effective_at": _time(final.executed_at),
        "accounting_day_id": accounting_day_window(final.executed_at).accounting_day_id,
        "accounting_policy": {
            "accounting_timezone": "Asia/Jerusalem",
            "day_boundary_local": "00:00:00",
            "accounting_policy_version": "ACCOUNTING_DAY_V1",
        },
        "closed_at": _time(at),
        "finalized_at": _time(at),
        "terminalized_at": _time(at),
        "accounting_algorithm_version": "FINAL_RESULT_V1",
        "non_funding_allocations": [],
        "numeric_policy_version": "TT_NUMERIC_V1",
    }


def _quantity(executions: tuple[OrderExecution, ...], *, entry: bool) -> Decimal:
    return sum((i.quantity for i in executions if (i.role is ExecutionRole.ENTRY) is entry), _ZERO)


def _ordered(executions) -> tuple[OrderExecution, ...]:
    # Entry fills sort before exits of the same instant: a position closes after it opens.
    return tuple(
        sorted(executions, key=lambda i: (i.executed_at, i.role is not ExecutionRole.ENTRY, i.execution_id))
    )


def _event_id(ledger: TrancheLedger) -> str:
    return f"order-event-{sha256(f'{ledger.tranche_id}:{ledger.revision}'.encode()).hexdigest()[:32]}"


def _execution_payload(item: OrderExecution) -> dict[str, str]:
    return {
        "execution_id": item.execution_id,
        "role": item.role.value,
        "quantity": _text(item.quantity),
        "price": _text(item.price),
        "fee": _text(item.fee),
        "executed_at": _time(item.executed_at),
    }


def _funding_payload(item: FundingCashflow) -> dict[str, str]:
    return {"cashflow_id": item.cashflow_id, "amount": _text(item.amount), "effective_at": _time(item.effective_at)}


def _acceptance_payload(item: AcceptanceProof) -> dict[str, str]:
    return {
        "accepted_at": _time(item.accepted_at),
        "source_endpoint": item.source_endpoint,
        "source_record_id": item.source_record_id,
        "source_field": item.source_field,
        "native_value": item.native_value,
        "mapping_profile_version": item.mapping_profile_version,
        "evidence_ref": item.evidence_ref,
    }


def _text(value: Decimal) -> str:
    return canonical_decimal_text(Fraction(value))


def _time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _time_or_none(value: datetime | None) -> str | None:
    return None if value is None else _time(value)


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))
