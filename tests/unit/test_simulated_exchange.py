from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from triggertrade.backtest.models import HistoricalCandle
from triggertrade.execution.canonical_port import (
    EntryOrder,
    EntryStatus,
    ExecutionRole,
    HardExecutionFacts,
    OrderPresence,
    SubmitOutcome,
)
from triggertrade.execution.simulated_exchange import SimulatedExchange, SimulatedFault


START = datetime(2026, 9, 21, 9, 0, tzinfo=UTC)
FACTS = HardExecutionFacts(
    tick_size=Decimal("0.1"), qty_step=Decimal("1"), min_order_qty=Decimal("1"), min_notional=Decimal("5"),
    max_order_qty=None, max_leverage=Decimal("10"), tradeable=True,
)


def _exchange(**options) -> SimulatedExchange:
    exchange = SimulatedExchange(
        instruments={"SOLUSDT": FACTS}, maker_fee_rate=Decimal("0.001"), taker_fee_rate=Decimal("0.002"),
        wallet_balance=Decimal("1000"), now=START, **options,
    )
    exchange.set_price(symbol="SOLUSDT", price=Decimal("100"), at=START)
    return exchange


def _order(direction: str = "LONG", **changes) -> EntryOrder:
    levels = {"LONG": ("99", "102", "97"), "SHORT": ("101", "98", "103")}[direction]
    price, target, stop = (Decimal(value) for value in levels)
    return EntryOrder(**{
        "client_order_id": "order-1", "symbol": "SOLUSDT", "direction": direction, "quantity": Decimal("10"),
        "price": price, "take_profit": target, "stop_loss": stop, "leverage": Decimal("1"),
        "requested_at": START, **changes,
    })


def _candle(exchange, *prices: str) -> None:
    opened, high, low, close = (Decimal(value) for value in prices)
    exchange.on_candle(
        symbol="SOLUSDT",
        candle=HistoricalCandle(
            symbol="SOLUSDT", category="linear", timeframe="1m", open_time=exchange.now,
            close_time=exchange.now + timedelta(minutes=1), open=opened, high=high, low=low, close=close,
            volume=Decimal("1"), turnover=Decimal("100"), completed=True,
        ),
    )


def _seen(exchange):
    return exchange.observe(symbol="SOLUSDT", client_order_id="order-1")


def _roles(exchange):
    return [item.role for item in _seen(exchange).executions]


@pytest.mark.parametrize(
    ("direction", "fill", "exit_candle", "role", "gross"),
    [
        ("LONG", ("100", "100", "98.9", "99"), ("99", "102", "99", "102"), ExecutionRole.TAKE_PROFIT, "30"),
        ("LONG", ("100", "100", "98.9", "99"), ("99", "99", "97", "97"), ExecutionRole.STOP_LOSS, "-20"),
        ("SHORT", ("100", "101.1", "100", "101"), ("101", "101", "98", "98"), ExecutionRole.TAKE_PROFIT, "30"),
        ("SHORT", ("100", "101.1", "100", "101"), ("101", "103", "101", "103"), ExecutionRole.STOP_LOSS, "-20"),
    ],
)
def test_wallet_changes_by_the_result_and_both_fees(direction, fill, exit_candle, role, gross):
    exchange = _exchange()
    assert exchange.submit_entry(_order(direction)).outcome is SubmitOutcome.ACCEPTED
    _candle(exchange, *fill)
    assert _seen(exchange).protected_quantity == 10
    _candle(exchange, *exit_candle)

    entry, closing = _seen(exchange).executions
    assert closing.role is role
    assert (entry.fee, closing.fee) == (entry.price * 10 * Decimal("0.001"), closing.price * 10 * Decimal("0.002"))
    assert exchange.wallet_balance == 1000 + Decimal(gross) - entry.fee - closing.fee
    assert _seen(exchange).protection_terminal


def test_unknown_price_order_inside_a_candle_gives_the_worse_result():
    exchange = _exchange()
    exchange.submit_entry(_order())
    # The candle fills the entry somewhere inside, so its high may have come first.
    _candle(exchange, "100", "102.5", "98.9", "100")
    assert _roles(exchange) == [ExecutionRole.ENTRY]
    _candle(exchange, "100", "102.5", "96.5", "100")
    assert _roles(exchange) == [ExecutionRole.ENTRY, ExecutionRole.STOP_LOSS]
    assert exchange.ambiguous_candles == 2


def test_stop_behind_a_price_gap_closes_at_the_open():
    exchange = _exchange()
    exchange.submit_entry(_order())
    _candle(exchange, "100", "100", "98.9", "99")
    _candle(exchange, "95", "96", "94", "95")
    assert _seen(exchange).executions[-1].price == 95


def test_exit_cancels_what_is_left_of_the_entry():
    exchange = _exchange()
    exchange.set_entry_fill_ratio(Decimal("0.5"))
    exchange.submit_entry(_order())
    _candle(exchange, "100", "100", "98.9", "99.5")
    assert _seen(exchange).entry_status is EntryStatus.WORKING
    _candle(exchange, "99.5", "102", "99.2", "102")
    assert [item.quantity for item in _seen(exchange).executions] == [5, 5]
    assert _seen(exchange).entry_status is EntryStatus.CANCELLED


def test_funding_is_paid_by_the_side_that_owes_it():
    funding_at = START + timedelta(minutes=1)
    for direction, sign in (("LONG", -1), ("SHORT", 1)):
        exchange = _exchange(funding_rates={"SOLUSDT": {funding_at: Decimal("0.01")}})
        exchange.submit_entry(_order(direction))
        _candle(exchange, "100", "101", "99", "100")
        _candle(exchange, "100", "100", "100", "100")
        (cashflow,) = _seen(exchange).funding
        assert cashflow.amount == sign * 10


def test_create_answers():
    exchange = _exchange()
    late = _order(requested_at=START - timedelta(seconds=6))
    assert exchange.submit_entry(late).reason_code == "REQUEST_EXPIRED"
    assert exchange.submit_entry(_order(price=Decimal("100"))).reason_code == "POST_ONLY_WOULD_CROSS"
    exchange.queue_fault(SimulatedFault.TIMEOUT_BEFORE_ACCEPT)
    assert exchange.submit_entry(_order()).outcome is SubmitOutcome.AMBIGUOUS
    assert _seen(exchange).presence is OrderPresence.ABSENT

    exchange.queue_fault(SimulatedFault.TIMEOUT_AFTER_ACCEPT)
    assert exchange.submit_entry(_order()).outcome is SubmitOutcome.AMBIGUOUS
    assert _seen(exchange).presence is OrderPresence.FOUND
    assert exchange.submit_entry(_order()).reason_code == "DUPLICATE_CLIENT_ORDER_ID"
    assert len(exchange._orders) == 1

    exchange.set_outage(True)
    assert _seen(exchange).presence is OrderPresence.UNKNOWN
    assert exchange.snapshot() is None
