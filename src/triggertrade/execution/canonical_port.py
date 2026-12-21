"""Execution port of the canonical lifecycle: normalized exchange facts only."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Protocol


class SubmitOutcome(StrEnum):
    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"
    AMBIGUOUS = "AMBIGUOUS"


class OrderPresence(StrEnum):
    FOUND = "FOUND"
    # The venue proved that no order with this client id was ever created. An adapter that
    # cannot guarantee the rejection of late create calls must report UNKNOWN instead.
    ABSENT = "ABSENT"
    UNKNOWN = "UNKNOWN"


class EntryStatus(StrEnum):
    WORKING = "WORKING"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"


class ExecutionRole(StrEnum):
    ENTRY = "ENTRY"
    TAKE_PROFIT = "TAKE_PROFIT"
    STOP_LOSS = "STOP_LOSS"


@dataclass(frozen=True)
class EntryOrder:
    client_order_id: str
    symbol: str
    direction: str
    quantity: Decimal
    price: Decimal
    take_profit: Decimal
    stop_loss: Decimal
    leverage: Decimal
    # Fixed before the dispatch cutpoint. The adapter signs with it and never refreshes it,
    # so the venue rejects a call that was delayed beyond the receive window.
    requested_at: datetime


@dataclass(frozen=True)
class SubmitResult:
    outcome: SubmitOutcome
    exchange_order_id: str | None = None
    reason_code: str | None = None


@dataclass(frozen=True)
class HardExecutionFacts:
    tick_size: Decimal
    qty_step: Decimal
    min_order_qty: Decimal
    min_notional: Decimal
    max_order_qty: Decimal | None
    max_leverage: Decimal
    tradeable: bool


@dataclass(frozen=True)
class OrderExecution:
    execution_id: str
    role: ExecutionRole
    quantity: Decimal
    price: Decimal
    fee: Decimal
    executed_at: datetime


@dataclass(frozen=True)
class FundingCashflow:
    cashflow_id: str
    amount: Decimal
    effective_at: datetime


@dataclass(frozen=True)
class AcceptanceProof:
    accepted_at: datetime
    source_endpoint: str
    source_record_id: str
    source_field: str
    native_value: str
    mapping_profile_version: str
    evidence_ref: str


@dataclass(frozen=True)
class OrderObservation:
    presence: OrderPresence
    # Venue time of the lookup, not the local clock.
    observed_at: datetime
    exchange_order_id: str | None = None
    entry_status: EntryStatus | None = None
    acceptance: AcceptanceProof | None = None
    executions: tuple[OrderExecution, ...] = ()
    funding: tuple[FundingCashflow, ...] = ()
    # Quantity covered by live take-profit and stop-loss orders.
    protected_quantity: Decimal = Decimal("0")
    protection_terminal: bool = False
    # Every execution, fee and funding record up to observed_at was returned.
    financial_facts_complete: bool = False
    reason_code: str | None = None


@dataclass(frozen=True)
class AccountExposure:
    symbol: str
    direction: str
    position_quantity: Decimal
    open_entry_quantity: Decimal


@dataclass(frozen=True)
class AccountSnapshot:
    # Venue time of the snapshot.
    observed_at: datetime
    evidence_id: str
    exposures: tuple[AccountExposure, ...]
    complete: bool


class AccountFactsPort(Protocol):
    """Account facts that Portfolio compares with its own state."""

    def snapshot(self) -> AccountSnapshot | None: ...

    def wallet_capital_at(self, instant: datetime) -> Decimal | None:
        """Wallet capital without unrealized PnL at exactly this instant, or None without proof."""


class CanonicalExecutionPort(Protocol):
    """The only exchange boundary available to the canonical lifecycle."""

    receive_window: timedelta
    # How long after acceptance a lookup may still miss an order.
    visibility_margin: timedelta

    def hard_facts(self, *, symbol: str) -> HardExecutionFacts | None: ...

    def submit_entry(self, order: EntryOrder) -> SubmitResult: ...

    def cancel_entry(self, *, symbol: str, client_order_id: str) -> None: ...

    def observe(self, *, symbol: str, client_order_id: str) -> OrderObservation: ...


__all__ = [
    "AcceptanceProof",
    "AccountExposure",
    "AccountFactsPort",
    "AccountSnapshot",
    "CanonicalExecutionPort",
    "EntryOrder",
    "EntryStatus",
    "ExecutionRole",
    "FundingCashflow",
    "HardExecutionFacts",
    "OrderExecution",
    "OrderObservation",
    "OrderPresence",
    "SubmitOutcome",
    "SubmitResult",
]
