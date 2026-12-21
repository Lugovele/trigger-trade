"""Candle-driven exchange simulator for the canonical execution port.

The simulator owns its state. It is not part of the bot database, so a bot
restart does not change what the simulated venue knows.
"""

from __future__ import annotations

from collections import Counter, deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from typing import Any

from .canonical_port import (
    AcceptanceProof,
    AccountExposure,
    AccountSnapshot,
    EntryOrder,
    EntryStatus,
    ExecutionRole,
    FundingCashflow,
    HardExecutionFacts,
    OrderExecution,
    OrderObservation,
    OrderPresence,
    SubmitOutcome,
    SubmitResult,
)


SIMULATOR_PROFILE_VERSION = "SIMULATED_EXCHANGE_V1"
_ZERO = Decimal("0")


class SimulatedExchangeError(ValueError):
    """Raised when the simulator is driven with inconsistent input."""


class SimulatedFault:
    """Faults that can be queued for the next create call."""

    REJECT = "REJECT"
    TIMEOUT_AFTER_ACCEPT = "TIMEOUT_AFTER_ACCEPT"
    TIMEOUT_BEFORE_ACCEPT = "TIMEOUT_BEFORE_ACCEPT"


@dataclass
class _Order:
    request: EntryOrder
    exchange_order_id: str
    accepted_at: datetime
    status: EntryStatus = EntryStatus.WORKING
    executions: list[OrderExecution] = field(default_factory=list)
    funding: list[FundingCashflow] = field(default_factory=list)

    @property
    def filled(self) -> Decimal:
        return sum((item.quantity for item in self.executions if item.role is ExecutionRole.ENTRY), _ZERO)

    @property
    def exposure(self) -> Decimal:
        closed = sum((item.quantity for item in self.executions if item.role is not ExecutionRole.ENTRY), _ZERO)
        return self.filled - closed


class SimulatedExchange:
    """Post-only limit entries with attached market take-profit and stop-loss.

    A candle does not show the order of prices inside it. When that order
    matters the simulator takes the worse result: the stop is hit first, and a
    target touched in the fill candle is not counted. `ambiguous_candles`
    counts those cases.
    """

    receive_window = timedelta(seconds=5)
    visibility_margin = timedelta(0)

    def __init__(
        self,
        *,
        instruments: Mapping[str, HardExecutionFacts],
        maker_fee_rate: Decimal,
        taker_fee_rate: Decimal,
        wallet_balance: Decimal,
        now: datetime,
        funding_rates: Mapping[str, Mapping[datetime, Decimal]] | None = None,
    ) -> None:
        self._instruments = {symbol.upper(): facts for symbol, facts in instruments.items()}
        self._maker_fee_rate = maker_fee_rate
        self._taker_fee_rate = taker_fee_rate
        self._funding_rates = {symbol.upper(): dict(rates) for symbol, rates in (funding_rates or {}).items()}
        self._orders: dict[str, _Order] = {}
        self._last_price: dict[str, Decimal] = {}
        self._faults: deque[str] = deque()
        self._fill_ratio = Decimal("1")
        self._observable = True
        self.wallet_balance = wallet_balance
        self._opening_balance = wallet_balance
        self._opened_at = now
        self._wallet_changes: list[tuple[datetime, Decimal]] = []
        self.now = now
        self.create_calls: Counter[str] = Counter()
        self.cancel_calls: Counter[str] = Counter()
        self.ambiguous_candles = 0

    # Port -----------------------------------------------------------------

    def hard_facts(self, *, symbol: str) -> HardExecutionFacts | None:
        return self._instruments.get(symbol.upper())

    def submit_entry(self, order: EntryOrder) -> SubmitResult:
        self.create_calls[order.client_order_id] += 1
        fault = self._faults.popleft() if self._faults else None
        if fault == SimulatedFault.TIMEOUT_BEFORE_ACCEPT:
            return SubmitResult(SubmitOutcome.AMBIGUOUS, reason_code="SIMULATED_TIMEOUT")
        if fault == SimulatedFault.REJECT:
            return SubmitResult(SubmitOutcome.REJECTED, reason_code="SIMULATED_REJECTION")
        if self.now > order.requested_at + self.receive_window:
            return SubmitResult(SubmitOutcome.REJECTED, reason_code="REQUEST_EXPIRED")
        if order.client_order_id in self._orders:
            return SubmitResult(SubmitOutcome.AMBIGUOUS, reason_code="DUPLICATE_CLIENT_ORDER_ID")
        price = self._last_price.get(order.symbol.upper())
        if price is None:
            return SubmitResult(SubmitOutcome.REJECTED, reason_code="NO_MARKET_PRICE")
        crosses = order.price >= price if order.direction == "LONG" else order.price <= price
        if crosses:
            return SubmitResult(SubmitOutcome.REJECTED, reason_code="POST_ONLY_WOULD_CROSS")
        exchange_order_id = f"sim-{len(self._orders) + 1:06d}"
        self._orders[order.client_order_id] = _Order(
            request=order, exchange_order_id=exchange_order_id, accepted_at=self.now
        )
        if fault == SimulatedFault.TIMEOUT_AFTER_ACCEPT:
            return SubmitResult(SubmitOutcome.AMBIGUOUS, reason_code="SIMULATED_TIMEOUT")
        return SubmitResult(SubmitOutcome.ACCEPTED, exchange_order_id=exchange_order_id)

    def cancel_entry(self, *, symbol: str, client_order_id: str) -> None:
        self.cancel_calls[client_order_id] += 1
        order = self._orders.get(client_order_id)
        if order is not None and order.status is EntryStatus.WORKING:
            order.status = EntryStatus.CANCELLED

    def observe(self, *, symbol: str, client_order_id: str) -> OrderObservation:
        if not self._observable:
            return OrderObservation(OrderPresence.UNKNOWN, self.now, reason_code="SIMULATED_OUTAGE")
        order = self._orders.get(client_order_id)
        if order is None:
            return OrderObservation(OrderPresence.ABSENT, self.now, reason_code="ORDER_NOT_CREATED")
        native_value = str(int(order.accepted_at.timestamp() * 1000))
        return OrderObservation(
            presence=OrderPresence.FOUND,
            observed_at=self.now,
            exchange_order_id=order.exchange_order_id,
            entry_status=order.status,
            acceptance=AcceptanceProof(
                accepted_at=order.accepted_at,
                source_endpoint="simulated-exchange:order",
                source_record_id=order.exchange_order_id,
                source_field="acceptedTime",
                native_value=native_value,
                mapping_profile_version=SIMULATOR_PROFILE_VERSION,
                evidence_ref=f"{order.exchange_order_id}:{native_value}",
            ),
            executions=tuple(order.executions),
            funding=tuple(order.funding),
            protected_quantity=order.exposure,
            protection_terminal=order.exposure == 0 and order.status is not EntryStatus.WORKING,
            financial_facts_complete=True,
        )

    # Account facts --------------------------------------------------------

    def snapshot(self) -> AccountSnapshot | None:
        if not self._observable:
            return None
        totals: dict[tuple[str, str], tuple[Decimal, Decimal]] = {}
        for order in self._orders.values():
            key = (order.request.symbol.upper(), order.request.direction)
            position, entry = totals.get(key, (_ZERO, _ZERO))
            remaining = order.request.quantity - order.filled if order.status is EntryStatus.WORKING else _ZERO
            totals[key] = (position + order.exposure, entry + remaining)
        return AccountSnapshot(
            observed_at=self.now,
            evidence_id=f"simulated-account:{self.now.isoformat()}",
            exposures=tuple(AccountExposure(*key, *value) for key, value in sorted(totals.items())),
            complete=True,
        )

    def wallet_capital_at(self, instant: datetime) -> Decimal | None:
        if not self._observable or not self._opened_at <= instant <= self.now:
            return None
        return self._opening_balance + sum((amount for at, amount in self._wallet_changes if at < instant), _ZERO)

    # Test controls --------------------------------------------------------

    def queue_fault(self, fault: str) -> None:
        self._faults.append(fault)

    def set_outage(self, active: bool) -> None:
        self._observable = not active

    def set_entry_fill_ratio(self, ratio: Decimal) -> None:
        """Share of the original quantity that one touching candle may fill."""

        if not _ZERO < ratio <= 1:
            raise SimulatedExchangeError("fill ratio must be in (0, 1]")
        self._fill_ratio = ratio

    # Market ---------------------------------------------------------------

    def set_price(self, *, symbol: str, price: Decimal, at: datetime) -> None:
        self._advance(at)
        self._last_price[symbol.upper()] = price

    def on_candle(self, *, symbol: str, candle: Any) -> None:
        """Apply one completed candle to the orders that existed at its open."""

        symbol = symbol.upper()
        opened = candle.open_time.astimezone(UTC)
        closed = candle.close_time.astimezone(UTC)
        inside = closed - timedelta(microseconds=1)
        prices = tuple(Decimal(str(value)) for value in (candle.open, candle.high, candle.low, candle.close))
        for order in self._orders.values():
            if order.request.symbol.upper() != symbol or order.accepted_at > opened:
                continue
            self._apply_funding(order, symbol=symbol, at=opened, price=prices[0])
            held_before, filled_before = order.exposure > 0, order.filled
            filled_at_open = self._fill_entry(order, prices=prices, opened=opened, inside=inside)
            if order.exposure > 0:
                self._close_if_touched(
                    order,
                    prices=prices,
                    opened=opened,
                    inside=inside,
                    sequence_known=filled_at_open or (held_before and order.filled == filled_before),
                )
        self._last_price[symbol] = prices[3]
        self._advance(closed)

    def _fill_entry(self, order: _Order, *, prices: Sequence[Decimal], opened: datetime, inside: datetime) -> bool:
        if order.status is not EntryStatus.WORKING:
            return False
        open_price, high, low, _ = prices
        limit = order.request.price
        is_long = order.request.direction == "LONG"
        if not (low <= limit if is_long else high >= limit):
            return False
        at_open = open_price <= limit if is_long else open_price >= limit
        step = self._instruments[order.request.symbol.upper()].qty_step
        remaining = order.request.quantity - order.filled
        portion = (order.request.quantity * self._fill_ratio / step).to_integral_value(rounding=ROUND_DOWN) * step
        quantity = min(remaining, max(portion, step))
        self._execute(
            order,
            role=ExecutionRole.ENTRY,
            quantity=quantity,
            price=limit,
            fee_rate=self._maker_fee_rate,
            at=opened if at_open else inside,
        )
        if order.filled == order.request.quantity:
            order.status = EntryStatus.FILLED
        return at_open

    def _close_if_touched(
        self,
        order: _Order,
        *,
        prices: Sequence[Decimal],
        opened: datetime,
        inside: datetime,
        sequence_known: bool,
    ) -> None:
        open_price, high, low, _ = prices
        request = order.request
        is_long = request.direction == "LONG"
        hit_target = high >= request.take_profit if is_long else low <= request.take_profit
        hit_stop = low <= request.stop_loss if is_long else high >= request.stop_loss
        if not (hit_target or hit_stop):
            return
        if not sequence_known or (hit_target and hit_stop):
            self.ambiguous_candles += 1
        if hit_stop:
            role, level = ExecutionRole.STOP_LOSS, request.stop_loss
            gapped = open_price <= level if is_long else open_price >= level
        elif sequence_known:
            role, level = ExecutionRole.TAKE_PROFIT, request.take_profit
            gapped = open_price >= level if is_long else open_price <= level
        else:
            return
        gapped = gapped and sequence_known
        self._execute(
            order,
            role=role,
            quantity=order.exposure,
            price=open_price if gapped else level,
            fee_rate=self._taker_fee_rate,
            at=opened if gapped else inside,
        )
        # The venue cancels what is left of the entry once its position is closed.
        if order.status is EntryStatus.WORKING:
            order.status = EntryStatus.CANCELLED

    def _execute(
        self,
        order: _Order,
        *,
        role: ExecutionRole,
        quantity: Decimal,
        price: Decimal,
        fee_rate: Decimal,
        at: datetime,
    ) -> None:
        fee = quantity * price * fee_rate
        if role is not ExecutionRole.ENTRY:
            sign = 1 if order.request.direction == "LONG" else -1
            self._change_wallet(sign * (price - order.request.price) * quantity, at=at)
        self._change_wallet(-fee, at=at)
        order.executions.append(
            OrderExecution(
                execution_id=f"{order.exchange_order_id}-exec-{len(order.executions) + 1}",
                role=role,
                quantity=quantity,
                price=price,
                fee=fee,
                executed_at=at,
            )
        )

    def _apply_funding(self, order: _Order, *, symbol: str, at: datetime, price: Decimal) -> None:
        rate = self._funding_rates.get(symbol, {}).get(at)
        if rate is None or order.exposure == 0:
            return
        sign = -1 if order.request.direction == "LONG" else 1
        amount = sign * rate * order.exposure * price
        self._change_wallet(amount, at=at)
        order.funding.append(
            FundingCashflow(
                cashflow_id=f"{order.exchange_order_id}-funding-{int(at.timestamp())}", amount=amount, effective_at=at
            )
        )

    def _change_wallet(self, amount: Decimal, *, at: datetime) -> None:
        self.wallet_balance += amount
        self._wallet_changes.append((at, amount))

    def _advance(self, at: datetime) -> None:
        self.now = max(self.now, at.astimezone(UTC))


__all__ = ["SIMULATOR_PROFILE_VERSION", "SimulatedExchange", "SimulatedExchangeError", "SimulatedFault"]
