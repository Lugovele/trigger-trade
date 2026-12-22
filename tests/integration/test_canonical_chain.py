from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

from psycopg import OperationalError
import pytest

from tests.integration.canonical_chain_support import STEP, SYMBOL, running_chain
from triggertrade.execution.canonical_port import (
    EntryOrder,
    OrderObservation,
    OrderPresence,
    SubmitOutcome,
)
from triggertrade.execution.simulated_exchange import SimulatedFault
from triggertrade.persistence import DurableMessageStore, PostgresUnitOfWork
from triggertrade.persistence.lifecycle_set_sync_store import LifecycleSetSyncStore
from triggertrade.portfolio_accounting_day import RolloverState
from triggertrade.portfolio_state import PortfolioHealth
from triggertrade.rules.trading import DirectionMode
from triggertrade.services import canonical_loop
from triggertrade.services.canonical_execution import EntryDecision, EntryPermission
from triggertrade.set_engine import TriggerResult


pytest.importorskip("psycopg")


CRASH_PARTS = 4


class ProcessCrash(BaseException):
    """Ends the process at one point; nothing in the chain may catch it."""


def test_one_trade_goes_through_every_owner_and_back():
    with running_chain() as chain:
        assert chain.last_coins() == ("OPEN", 1)
        chain.match_next()
        chain.step()

        (entry,) = chain.ledgers()
        assert entry.state == "PENDING_ENTRY"
        assert Decimal(chain.portfolio().global_buckets.reserved_committed_capital) == Decimal("49.995")

        chain.step(low="98.9")
        assert chain.ledgers()[0].state == "OPEN"
        assert Decimal(chain.portfolio().global_buckets.filled_committed_capital) == Decimal("49.995")

        chain.step(high="103")
        assert chain.ledgers()[0].state == "CLOSED"
        assert chain.portfolio().global_buckets.committed_tranches == 0
        assert chain.portfolio().health is PortfolioHealth.LIVE
        # The accounting result equals what really happened to the simulated wallet.
        assert Decimal(chain.day().daily_realized_pnl) == chain.exchange.wallet_balance - 1000
        assert list(chain.exchange.create_calls.values()) == [1]
        assert chain.unfinished_messages() == 0
        assert chain.loop.blocked_reason is None


def test_one_situation_gives_one_cycle_across_several_opens_and_a_restart():
    with running_chain() as chain:
        for _ in range(4):
            chain.match_next()
            chain.step()
            chain.restart()
        # The coin was opened again, but the same situation was still there.
        assert chain.last_coins()[1] > 1
        assert chain.cycles() == 1
        assert sum(chain.exchange.create_calls.values()) == 1


def test_unavailable_evidence_does_not_make_the_situation_new():
    with running_chain() as chain:
        chain.match_next()
        chain.step()
        chain.situations.trigger[(SYMBOL, chain.exchange.now + STEP)] = TriggerResult.UNAVAILABLE
        chain.step(low="98.9")
        chain.match_next()
        chain.step(high="103")
        assert chain.cycles() == 1


def test_a_new_situation_after_a_reset_gives_a_second_cycle():
    with running_chain() as chain:
        chain.match_next()
        chain.step()
        chain.step(low="98.9")
        chain.step(high="103")
        chain.match_next()
        chain.step()
        assert chain.cycles() == 2
        assert sorted(chain.exchange.create_calls.values()) == [1, 1]


@pytest.mark.parametrize(
    ("fault", "state", "reason"),
    [
        (SimulatedFault.TIMEOUT_AFTER_ACCEPT, "PENDING_ENTRY", None),
        (SimulatedFault.TIMEOUT_BEFORE_ACCEPT, "SUBMISSION_FAILED", "ORDER_NOT_CREATED"),
        (SimulatedFault.REJECT, "SUBMISSION_FAILED", "SIMULATED_REJECTION"),
    ],
)
def test_every_create_outcome_uses_exactly_one_create_call(fault, state, reason):
    with running_chain() as chain:
        chain.exchange.queue_fault(fault)
        chain.match_next()
        chain.step()
        chain.restart()
        chain.step()

        (ledger,) = chain.ledgers()
        assert (ledger.state, ledger.reason_code) == (state, reason)
        assert list(chain.exchange.create_calls.values()) == [1]
        committed = 1 if state == "PENDING_ENTRY" else 0
        assert chain.portfolio().global_buckets.committed_tranches == committed
        assert chain.portfolio().health is PortfolioHealth.LIVE


def test_unknown_outcome_keeps_the_capital_until_the_receive_window_has_passed():
    with running_chain() as chain:
        chain.exchange.queue_fault(SimulatedFault.TIMEOUT_BEFORE_ACCEPT)
        chain.match_next()
        chain.step()
        assert chain.ledgers()[0].state == "READY_TO_SUBMIT"
        assert chain.portfolio().global_buckets.committed_tranches == 1

        chain.exchange.set_price(symbol=SYMBOL, price=Decimal("100"), at=chain.exchange.now + timedelta(seconds=6))
        chain.settle()
        assert chain.ledgers()[0].state == "SUBMISSION_FAILED"
        assert chain.portfolio().global_buckets.committed_tranches == 0


@pytest.mark.parametrize("order_reached_the_exchange", [False, True])
def test_crash_during_create_never_creates_twice(monkeypatch, order_reached_the_exchange):
    with running_chain() as chain:
        original = chain.exchange.submit_entry

        def crash(order: EntryOrder):
            if order_reached_the_exchange:
                original(order)
            else:
                chain.exchange.create_calls[order.client_order_id] += 1
            raise ProcessCrash

        monkeypatch.setattr(chain.exchange, "submit_entry", crash)
        chain.match_next()
        with pytest.raises(ProcessCrash):
            chain.step()
        monkeypatch.setattr(chain.exchange, "submit_entry", original)
        chain.restart()
        chain.step()

        expected = "PENDING_ENTRY" if order_reached_the_exchange else "SUBMISSION_FAILED"
        assert chain.ledgers()[0].state == expected
        assert list(chain.exchange.create_calls.values()) == [1]


@pytest.mark.parametrize("fault", [None, SimulatedFault.TIMEOUT_AFTER_ACCEPT])
def test_second_process_waits_for_a_create_call_that_is_still_travelling(monkeypatch, fault):
    with running_chain() as chain:
        original = chain.exchange.submit_entry
        seen = []

        def submit(order: EntryOrder):
            first = chain.loop
            other = chain.restart()
            for _ in range(3):
                other.run_once()
            seen.append(chain.ledgers()[0].state)
            chain.loop = first
            if fault is not None:
                chain.exchange.queue_fault(fault)
            return original(order)

        monkeypatch.setattr(chain.exchange, "submit_entry", submit)
        chain.match_next()
        chain.step()
        assert seen == ["READY_TO_SUBMIT"]
        assert chain.ledgers()[0].state == "PENDING_ENTRY"
        assert list(chain.exchange.create_calls.values()) == [1]
        assert chain.loop.blocked_reason is None


def test_exchange_rejects_a_create_call_of_a_process_that_was_paused(monkeypatch):
    with running_chain() as chain:
        original = chain.exchange.submit_entry
        answers = []

        def submit(order: EntryOrder):
            first = chain.loop
            other = chain.restart()
            later = chain.exchange.now + timedelta(seconds=10)
            chain.exchange.set_price(symbol=SYMBOL, price=Decimal("100"), at=later)
            for _ in range(4):
                other.run_once()
            assert chain.ledgers()[0].state == "SUBMISSION_FAILED"
            chain.loop = first
            answers.append(original(order))
            return answers[-1]

        monkeypatch.setattr(chain.exchange, "submit_entry", submit)
        chain.match_next()
        chain.step()
        assert [(item.outcome, item.reason_code) for item in answers] == [
            (SubmitOutcome.REJECTED, "REQUEST_EXPIRED")
        ]
        assert chain.exchange.snapshot().exposures == ()
        assert chain.portfolio().global_buckets.committed_tranches == 0


@pytest.mark.parametrize("entry_fills", [True, False])
def test_order_that_appears_after_a_failed_submission_is_supervised_and_stops_its_coin(monkeypatch, entry_fills):
    with running_chain() as chain:
        original = chain.exchange.observe

        def hidden(*, symbol, client_order_id):
            return OrderObservation(OrderPresence.ABSENT, chain.exchange.now, reason_code="ORDER_NOT_CREATED")

        monkeypatch.setattr(chain.exchange, "observe", hidden)
        chain.exchange.queue_fault(SimulatedFault.TIMEOUT_AFTER_ACCEPT)
        chain.match_next()
        chain.step()
        chain.step()
        assert chain.ledgers()[0].state == "SUBMISSION_FAILED"
        assert chain.portfolio().health_of(SYMBOL) is not PortfolioHealth.LIVE

        monkeypatch.setattr(chain.exchange, "observe", original)
        chain.settle()
        assert chain.ledgers()[0].state == "MANUAL_INTERVENTION_REQUIRED"
        assert chain.portfolio().health_of(SYMBOL) is not PortfolioHealth.LIVE
        assert chain.last_coins()[0] == "CLOSE"
        assert chain.heartbeats.last(canonical_loop.CANONICAL_LOOP_COMPONENT).status == "DEGRADED"

        if not entry_fills:
            chain.situations.btc_score = "-0.8"
            chain.step()
            assert chain.ledgers()[0].state == "CANCELLED_ZERO_FILL"
            assert chain.portfolio().fully_confirmed
            return
        chain.step(low="98.9")
        chain.step(high="103")
        assert chain.ledgers()[0].state == "CLOSED"
        assert Decimal(chain.day().daily_realized_pnl) == chain.exchange.wallet_balance - 1000
        assert chain.portfolio().fully_confirmed
        assert chain.portfolio().global_buckets.committed_tranches == 0


def test_restart_opens_nothing_before_the_account_is_confirmed():
    with running_chain() as chain:
        chain.match_next()
        chain.step()
        chain.exchange.set_outage(True)
        chain.loop = None
        chain.restart()
        chain.step(low="98.9")
        assert chain.portfolio().health is PortfolioHealth.STALE
        assert chain.last_coins()[0] == "CLOSE"
        # Capital of the unseen position stays committed.
        assert chain.portfolio().global_buckets.committed_tranches == 1

        chain.exchange.set_outage(False)
        chain.settle()
        assert chain.ledgers()[0].state == "OPEN"
        assert chain.portfolio().health is PortfolioHealth.LIVE


def test_unknown_order_on_the_account_keeps_entries_stopped():
    with running_chain() as chain:
        chain.exchange.submit_entry(
            EntryOrder(
                "manual-order", SYMBOL, "LONG", Decimal("0.1"), Decimal("99"), Decimal("102"), Decimal("98"),
                Decimal("1"), chain.exchange.now,
            )
        )
        chain.restart()
        chain.settle()
        assert chain.portfolio().health is PortfolioHealth.STALE
        assert chain.last_coins()[0] == "CLOSE"


def test_daily_loss_limit_stops_entries_until_the_next_day():
    # 0.0005 of 1000 is 0.5; one stop-out loses slightly more.
    with running_chain(daily_loss_limit_pct=Decimal("0.0005")) as chain:
        chain.match_next()
        chain.step()
        chain.step(low="98.9")
        chain.step(low="90")
        assert Decimal(chain.day().daily_realized_pnl) < Decimal("-0.5")
        assert chain.day().daily_loss_latched
        assert chain.portfolio().health is PortfolioHealth.LIVE
        assert chain.last_coins()[0] == "CLOSE"

        chain.restart()
        chain.step()
        chain.match_next()
        chain.step()
        assert chain.cycles() == 1

        chain.exchange.set_price(symbol=SYMBOL, price=Decimal("100"), at=chain.exchange.now + timedelta(days=1))
        chain.settle()
        assert not chain.day().daily_loss_latched
        assert Decimal(chain.day().daily_portfolio_base) == chain.exchange.wallet_balance
        assert chain.last_coins()[0] == "OPEN"
        chain.match_next()
        chain.step()
        assert chain.cycles() == 2


def test_daily_loss_limit_is_not_reached_by_a_smaller_loss():
    with running_chain(daily_loss_limit_pct=Decimal("0.001")) as chain:
        chain.match_next()
        chain.step()
        chain.step(low="98.9")
        chain.step(low="90")
        assert Decimal("-1") < Decimal(chain.day().daily_realized_pnl) < Decimal("-0.5")
        assert not chain.day().daily_loss_latched
        chain.step()
        assert chain.last_coins()[0] == "OPEN"


def test_unproven_day_blocks_entries_but_still_posts_the_result(monkeypatch):
    with running_chain(daily_loss_limit_pct=Decimal("0.0005")) as chain:
        chain.match_next()
        chain.step()
        chain.step(low="98.9")
        original = chain.exchange.wallet_capital_at
        monkeypatch.setattr(chain.exchange, "wallet_capital_at", lambda instant: None)
        chain.exchange.set_price(symbol=SYMBOL, price=Decimal("100"), at=chain.exchange.now + timedelta(days=1))
        chain.settle()
        assert chain.day().rollover_state is RolloverState.RECONCILING
        assert chain.last_coins()[0] == "CLOSE"

        chain.step(low="90")
        assert chain.ledgers()[0].state == "CLOSED"
        assert chain.portfolio().global_buckets.committed_tranches == 0
        assert Decimal(chain.day().daily_realized_pnl) < 0
        assert not chain.day().daily_loss_latched

        monkeypatch.setattr(chain.exchange, "wallet_capital_at", original)
        chain.settle()
        assert chain.day().rollover_state is RolloverState.PROVEN
        assert chain.day().daily_loss_latched
        assert chain.last_coins()[0] == "CLOSE"


def test_profit_after_a_late_proven_loss_does_not_lift_the_daily_limit(monkeypatch):
    with running_chain(symbols=(SYMBOL, "ETHUSDT"), daily_loss_limit_pct=Decimal("0.0005")) as chain:
        chain.match_next()
        chain.match_next(symbol="ETHUSDT")
        chain.step()
        chain.step(low="98.9")
        chain.step(low="98.9", symbol="ETHUSDT")
        assert [item.state for item in chain.ledgers()] == ["OPEN", "OPEN"]
        original = chain.exchange.wallet_capital_at
        monkeypatch.setattr(chain.exchange, "wallet_capital_at", lambda instant: None)
        chain.exchange.set_price(symbol=SYMBOL, price=Decimal("100"), at=chain.exchange.now + timedelta(days=1))
        chain.settle()
        chain.step(low="90")
        monkeypatch.setattr(chain.exchange, "wallet_capital_at", original)
        chain.settle()
        assert chain.day().daily_loss_latched

        chain.step(high="103", symbol="ETHUSDT")
        assert Decimal(chain.day().daily_realized_pnl) > 0
        assert chain.day().daily_loss_latched
        assert chain.last_coins()[0] == "CLOSE"


def test_filled_entry_is_not_monitored_any_more():
    with running_chain() as chain:
        chain.match_next()
        chain.step()
        chain.step(low="98.9")
        chain.situations.btc_score = "-0.8"
        for high in ("100", "103", "100"):
            chain.step(high=high)
            with PostgresUnitOfWork(chain.factory) as uow:
                assert not LifecycleSetSyncStore(uow.connection).list_pending()
        assert chain.ledgers()[0].state == "CLOSED"
        assert chain.query(
            "SELECT count(*) FROM triggertrade_outbox_messages WHERE message_type = 'ORDER_CANCEL_SIGNAL'"
        ) == [(0,)]


@pytest.mark.parametrize("second_process_creates", [True, False])
def test_failure_before_create_and_a_create_exclude_each_other(monkeypatch, second_process_creates):
    """Two processes hold the same ready entry and see different venue limits."""

    with running_chain() as chain:
        original = chain.exchange.hard_facts
        too_small = replace(original(symbol=SYMBOL), min_order_qty=Decimal("1000000"))
        calls = []

        def hard_facts(*, symbol):
            calls.append(symbol)
            if len(calls) > 1:
                return original(symbol=symbol) if second_process_creates else too_small
            first, other = chain.loop, chain.restart()
            chain.loop = first
            other._pump.submit_ready(
                permission=lambda ledger: EntryPermission(EntryDecision.SEND), refusal=lambda connection, ledger: None
            )
            return too_small if second_process_creates else original(symbol=symbol)

        monkeypatch.setattr(chain.exchange, "hard_facts", hard_facts)
        chain.match_next()
        chain.step()
        assert len(calls) == 2
        (ledger,) = chain.ledgers()
        assert ledger.state == ("PENDING_ENTRY" if second_process_creates else "SUBMISSION_FAILED")
        assert sum(chain.exchange.create_calls.values()) == int(second_process_creates)
        assert chain.portfolio().global_buckets.committed_tranches == int(second_process_creates)
        assert chain.loop.blocked_reason is None


@pytest.mark.parametrize("btc_score", ["-0.8", None])
def test_pending_entry_is_cancelled_when_its_frozen_condition_fails_or_is_unavailable(btc_score):
    with running_chain() as chain:
        chain.match_next()
        chain.step()
        chain.situations.btc_score = btc_score
        chain.step()
        assert chain.ledgers()[0].state == "CANCELLED_ZERO_FILL"
        assert list(chain.exchange.cancel_calls.values()) == [1]
        assert chain.portfolio().global_buckets.committed_tranches == 0
        # A cancelled entry without a fill leaves no cooldown.
        assert chain.last_coins()[0] == "OPEN"


def test_cancel_does_not_touch_the_filled_part():
    with running_chain() as chain:
        chain.exchange.set_entry_fill_ratio(Decimal("0.1"))
        chain.match_next()
        chain.step()
        chain.exchange.on_candle(symbol=SYMBOL, candle=_candle(chain, low="98.9"))
        chain.settle()
        assert chain.ledgers()[0].state == "PARTIALLY_FILLED"
        chain.situations.btc_score = "-0.8"
        chain.step()
        (ledger,) = chain.ledgers()
        assert ledger.state == "OPEN"
        assert ledger.filled == Decimal("0.050")
        assert Decimal(chain.portfolio().global_buckets.filled_committed_capital) == Decimal("4.95")
        assert chain.portfolio().global_buckets.reserved_committed_capital == "0"


def test_exit_during_a_partial_fill_cancels_the_rest_and_closes_once():
    with running_chain() as chain:
        chain.exchange.set_entry_fill_ratio(Decimal("0.5"))
        chain.match_next()
        chain.step()
        chain.exchange.on_candle(symbol=SYMBOL, candle=_candle(chain, low="98.9"))
        chain.settle()
        chain.step(high="103")
        (ledger,) = chain.ledgers()
        assert ledger.state == "CLOSED"
        assert ledger.filled == Decimal("0.252")
        assert chain.portfolio().global_buckets.committed_tranches == 0
        assert Decimal(chain.day().daily_realized_pnl) == chain.exchange.wallet_balance - 1000


def test_blocked_message_stops_new_entries_but_not_the_cancel_of_a_pending_entry():
    with running_chain(symbols=(SYMBOL, "ETHUSDT")) as chain:
        chain.match_next()
        chain.step()
        with PostgresUnitOfWork(chain.factory) as uow:
            DurableMessageStore(uow.connection).append_outbox(
                message_id="unknown-1", producer="Set", consumer="Position", message_type="MARKET_HANDOFF",
                message_version="99", payload={"market_handoff": {}}, aggregate_id="unknown", dedupe_key="unknown-1",
            )
        chain.settle()
        assert "handler_not_certified" in chain.loop.blocked_reason
        assert chain.heartbeats.last(canonical_loop.CANONICAL_LOOP_COMPONENT).status == "BLOCKED"

        chain.situations.btc_score = "-0.8"
        chain.match_next(symbol="ETHUSDT")
        chain.step()
        assert chain.ledgers()[0].state == "CANCELLED_ZERO_FILL"
        assert chain.cycles() == 1
        assert sum(chain.exchange.create_calls.values()) == 1


def test_older_event_delivered_after_the_close_takes_no_capital_back():
    with running_chain() as chain:
        chain.match_next()
        chain.step()
        chain.exchange.on_candle(symbol=SYMBOL, candle=_candle(chain, low="98.9"))
        chain.loop._pump.supervise()
        older = chain.query(
            "UPDATE triggertrade_outbox_messages SET available_at = now() + interval '1 hour'"
            " WHERE message_type = 'ORDER_EVENT' AND status = 'PENDING' RETURNING message_id"
        )
        assert len(older) == 1
        chain.step(high="103")
        # The undelivered event keeps the state unconfirmed, the capital is already free.
        assert chain.portfolio().global_buckets.committed_tranches == 0
        assert chain.portfolio().health_of(SYMBOL) is not PortfolioHealth.LIVE

        chain.query("UPDATE triggertrade_outbox_messages SET available_at = now() RETURNING message_id")
        chain.settle()
        assert chain.portfolio().global_buckets.committed_tranches == 0
        assert chain.portfolio().global_buckets.filled_committed_capital == "0"
        assert chain.portfolio().fully_confirmed
        assert chain.loop.blocked_reason is None


class _UncertifiedExchange:
    """Same behaviour as the simulator, but not the simulator."""

    def __init__(self, exchange) -> None:
        self._exchange = exchange

    def __getattr__(self, name):
        return getattr(self._exchange, name)


def test_only_the_simulator_may_create_orders_without_a_certified_profile():
    with running_chain() as chain:
        simulator = chain.exchange
        chain.exchange = _UncertifiedExchange(simulator)
        chain.restart()
        chain.settle()
        chain.match_next()
        chain.step()
        assert chain.ledgers()[0].state == "READY_TO_SUBMIT"
        assert not simulator.create_calls
        waiting = chain.heartbeats.last(canonical_loop.CANONICAL_LOOP_COMPONENT).metadata["waiting"]
        assert waiting.endswith("CREATES_NOT_ALLOWED")


def test_fill_of_one_coin_does_not_end_the_authorized_entry_of_another():
    with running_chain(symbols=(SYMBOL, "ETHUSDT")) as chain:
        chain.match_next()
        chain.step()
        chain.match_next(symbol="ETHUSDT")
        chain.step(low="98.9")
        states = {item.identity["symbol"]: item.state for item in chain.ledgers()}
        assert states == {SYMBOL: "OPEN", "ETHUSDT": "PENDING_ENTRY"}
        assert list(chain.exchange.create_calls.values()) == [1, 1]


def test_unconfirmed_coin_does_not_stop_another_coin(monkeypatch):
    with running_chain(symbols=(SYMBOL, "ETHUSDT")) as chain:
        chain.match_next()
        chain.step()
        original, older = chain.exchange.snapshot, chain.exchange.snapshot()
        # The account facts are older than the new events.
        monkeypatch.setattr(chain.exchange, "snapshot", lambda: older)
        chain.step(low="98.9")
        assert chain.portfolio().health is PortfolioHealth.LIVE
        assert chain.portfolio().health_of(SYMBOL) is PortfolioHealth.RECONCILING
        assert chain.last_coins()[0] == "CLOSE"

        before = chain.last_coins("ETHUSDT")
        assert before[0] == "OPEN"
        chain.match_next(symbol="ETHUSDT")
        chain.step()
        states = {item.identity["symbol"]: item.state for item in chain.ledgers()}
        assert states == {SYMBOL: "OPEN", "ETHUSDT": "PENDING_ENTRY"}

        monkeypatch.setattr(chain.exchange, "snapshot", original)
        chain.settle()
        assert chain.portfolio().fully_confirmed
        assert chain.last_coins()[0] == "OPEN"


def test_capacity_released_by_an_unconfirmed_coin_is_not_used_by_another(monkeypatch):
    # 6 % of 1000 is 60: only one tranche of 50 fits.
    with running_chain(symbols=(SYMBOL, "ETHUSDT"), max_capital_in_positions_pct=Decimal("0.06")) as chain:
        chain.match_next()
        chain.step()
        chain.step(low="98.9")
        assert chain.last_coins("ETHUSDT")[0] == "CLOSE"
        original, older = chain.exchange.snapshot, chain.exchange.snapshot()
        monkeypatch.setattr(chain.exchange, "snapshot", lambda: older)
        chain.exchange.on_candle(symbol=SYMBOL, candle=_candle(chain, low="100", high="103"))
        chain.loop.run_once()
        assert chain.ledgers()[0].state == "CLOSED"
        assert chain.portfolio().health is PortfolioHealth.LIVE
        assert chain.portfolio().global_buckets.committed_tranches == 0
        assert chain.portfolio().unconfirmed_released_tranches == 1
        assert chain.last_coins("ETHUSDT")[0] == "CLOSE"

        chain.restart()
        monkeypatch.setattr(chain.exchange, "snapshot", lambda: None)
        chain.settle()
        assert chain.portfolio().unconfirmed_released_tranches == 1
        assert chain.last_coins("ETHUSDT")[0] == "CLOSE"

        monkeypatch.setattr(chain.exchange, "snapshot", original)
        chain.settle()
        assert chain.portfolio().unconfirmed_released_tranches == 0
        assert chain.last_coins("ETHUSDT")[0] == "OPEN"


def test_unreadable_account_stops_every_coin_even_without_an_open_order(monkeypatch):
    with running_chain(symbols=(SYMBOL, "ETHUSDT")) as chain:
        assert chain.portfolio().fully_confirmed
        original = chain.exchange.snapshot
        monkeypatch.setattr(chain.exchange, "snapshot", lambda: None)
        chain.settle()
        assert chain.portfolio().reason_code == "ACCOUNT_FACTS_UNAVAILABLE"
        assert {chain.last_coins(symbol)[0] for symbol in chain.symbols} == {"CLOSE"}
        chain.match_next()
        chain.step()
        assert chain.cycles() == 0
        assert not chain.exchange.create_calls

        chain.situations.matches.clear()
        monkeypatch.setattr(chain.exchange, "snapshot", original)
        chain.settle()
        assert chain.portfolio().fully_confirmed
        assert {chain.last_coins(symbol)[0] for symbol in chain.symbols} == {"OPEN"}


def test_difference_without_an_order_event_stops_every_coin():
    with running_chain(symbols=(SYMBOL, "ETHUSDT")) as chain:
        chain.match_next()
        chain.step()
        chain.exchange.submit_entry(
            EntryOrder(
                "manual-order", "ETHUSDT", "LONG", Decimal("0.1"), Decimal("90"), Decimal("102"), Decimal("80"),
                Decimal("1"), chain.exchange.now,
            )
        )
        chain.step(low="98.9")
        assert chain.portfolio().health is PortfolioHealth.STALE
        assert chain.last_coins()[0] == "CLOSE"
        assert chain.last_coins("ETHUSDT")[0] == "CLOSE"


def _waiting_entry(chain, monkeypatch) -> None:
    """One authorized entry that is not sent, because the account is not confirmed."""

    monkeypatch.setattr(chain.loop, "_create_refusal", lambda connection, ledger: "ACCOUNT_NOT_CONFIRMED")
    chain.match_next()
    chain.step()
    assert chain.ledgers()[0].state == "READY_TO_SUBMIT"
    assert chain.portfolio().global_buckets.committed_tranches == 1


def _ended_without_an_order(chain, reason: str) -> None:
    (ledger,) = chain.ledgers()
    assert (ledger.state, ledger.reason_code) == ("SUBMISSION_FAILED", reason)
    assert not chain.exchange.create_calls
    assert chain.portfolio().global_buckets.committed_tranches == 0
    assert chain.portfolio().fully_confirmed
    assert chain.loop.blocked_reason is None
    assert chain.unfinished_messages() == 0


@pytest.mark.parametrize(("score", "reason"), [("-0.8", "SITUATION_INVALID"), (None, "SITUATION_UNAVAILABLE")])
def test_waiting_entry_ends_when_its_condition_fails_or_is_unavailable(monkeypatch, score, reason):
    with running_chain() as chain:
        _waiting_entry(chain, monkeypatch)
        chain.situations.btc_score = score
        chain.step()
        _ended_without_an_order(chain, reason)


def test_entry_is_not_sent_when_its_condition_already_fails_at_the_match():
    with running_chain() as chain:
        chain.situations.btc_score = "-0.8"
        chain.match_next()
        chain.step()
        _ended_without_an_order(chain, "SITUATION_INVALID")


@pytest.mark.parametrize("failed_meanwhile", [True, False])
def test_entry_that_waited_through_downtime_is_checked_at_every_missed_cutoff(monkeypatch, failed_meanwhile):
    with running_chain() as chain:
        _waiting_entry(chain, monkeypatch)
        stopped_at = chain.exchange.now
        if failed_meanwhile:
            chain.situations.btc_score_at[stopped_at + STEP] = "-0.8"
        chain.exchange.set_price(symbol=SYMBOL, price=Decimal("100"), at=stopped_at + 3 * STEP)
        chain.restart()
        chain.settle()
        if failed_meanwhile:
            _ended_without_an_order(chain, "SITUATION_INVALID")
            return
        assert chain.ledgers()[0].state == "PENDING_ENTRY"
        assert list(chain.exchange.create_calls.values()) == [1]
        assert chain.query(
            "SELECT count(*) FROM triggertrade_owner_state_records WHERE state_type = 'SET_ENTRY_CHECK_RESULT'"
        ) == [(4,)]


def test_waiting_entry_of_a_disabled_coin_is_not_sent(monkeypatch):
    with running_chain(symbols=(SYMBOL, "ETHUSDT")) as chain:
        _waiting_entry(chain, monkeypatch)
        chain.enabled = None
        chain.settle()
        assert chain.ledgers()[0].state == "READY_TO_SUBMIT"
        assert chain.last_coins("ETHUSDT")[0] == "CLOSE"

        # The change works at once, without a restart.
        chain.enabled = frozenset({"ETHUSDT"})
        chain.settle()
        _ended_without_an_order(chain, "COIN_DISABLED")
        assert chain.last_coins()[0] == "CLOSE"
        assert chain.last_coins("ETHUSDT")[0] == "OPEN"


def test_order_at_the_exchange_is_not_changed_when_its_coin_is_disabled():
    with running_chain() as chain:
        chain.match_next()
        chain.step()
        chain.enabled = frozenset()
        chain.step()
        assert chain.ledgers()[0].state == "PENDING_ENTRY"
        chain.step(low="98.9")
        chain.step(high="103")
        assert chain.ledgers()[0].state == "CLOSED"
        assert chain.portfolio().fully_confirmed
        assert chain.last_coins()[0] == "CLOSE"


@pytest.mark.parametrize("change", ["cutoff", "disabled", "unconfirmed"])
def test_permission_is_checked_again_when_the_create_call_is_claimed(monkeypatch, change):
    """The venue limits are read between the permission and the claim."""

    with running_chain() as chain:
        original, calls = chain.exchange.hard_facts, []

        def slow(*, symbol):
            calls.append(symbol)
            if len(calls) == 1:
                if change == "cutoff":
                    later = chain.exchange.now + STEP
                    chain.situations.btc_score_at[later] = "-0.8"
                    chain.exchange.set_price(symbol=SYMBOL, price=Decimal("100"), at=later)
                elif change == "disabled":
                    chain.enabled = frozenset()
                else:
                    with PostgresUnitOfWork(chain.factory) as uow:
                        chain.loop._portfolio(uow.connection).distrust(
                            at=chain.exchange.now.isoformat().replace("+00:00", "Z"), reason_code="TEST"
                        )
            return original(symbol=symbol)

        monkeypatch.setattr(chain.exchange, "hard_facts", slow)
        chain.match_next()
        chain.step()
        waited = {item.metadata.get("waiting", "").rpartition(":")[2] for item in chain.heartbeats.records}
        if change == "disabled":
            # The settings are read once per cycle (v1.2.20 section 5): the change counts from the next one.
            assert list(chain.exchange.create_calls.values()) == [1]
            chain.settle()
            assert chain.last_coins()[0] == "CLOSE"
            return
        if change == "unconfirmed":
            assert "ACCOUNT_NOT_CONFIRMED" in waited
            assert chain.ledgers()[0].state == "PENDING_ENTRY"
            assert list(chain.exchange.create_calls.values()) == [1]
            return
        assert "SITUATION_CHECK_BEHIND" in waited
        _ended_without_an_order(chain, "SITUATION_INVALID")


def test_negative_check_is_final_even_if_the_process_stops_right_after_it(monkeypatch):
    with running_chain() as chain:
        _waiting_entry(chain, monkeypatch)

        def crash(*arguments, **names):
            raise ProcessCrash

        monkeypatch.setattr(chain.loop._pump, "_fail_before_create", crash)
        chain.situations.btc_score = "-0.8"
        with pytest.raises(ProcessCrash):
            chain.step()
        assert chain.ledgers()[0].state == "READY_TO_SUBMIT"
        chain.situations.btc_score = "0"
        chain.restart()
        # A later good answer cannot replace it.
        (ledger,), later = chain.ledgers(), chain.exchange.now + STEP
        facts = chain.situations.pending_observations(symbol=SYMBOL, cutoff=later, condition_ids=("btc-context",))
        with PostgresUnitOfWork(chain.factory) as uow:
            assert not chain.loop._chain(uow.connection).record_entry_check(ledger, cutoff=later, observations=facts)
        chain.settle()
        _ended_without_an_order(chain, "SITUATION_INVALID")


def test_fill_between_supervision_and_the_account_snapshot_stops_only_its_coin(monkeypatch):
    with running_chain(symbols=(SYMBOL, "ETHUSDT")) as chain:
        chain.match_next()
        chain.step()
        original, filled = chain.exchange.snapshot, []

        def snapshot():
            if not filled:
                filled.append(True)
                chain.exchange.on_candle(symbol=SYMBOL, candle=_candle(chain, low="98.9"))
            return original()

        monkeypatch.setattr(chain.exchange, "snapshot", snapshot)
        chain.loop.run_once()
        assert chain.ledgers()[0].state == "PENDING_ENTRY"
        assert chain.portfolio().health is PortfolioHealth.LIVE
        assert chain.portfolio().health_of(SYMBOL) is PortfolioHealth.RECONCILING
        chain.settle()
        assert chain.ledgers()[0].state == "OPEN"
        assert chain.portfolio().fully_confirmed
        # The other coin was never closed.
        assert chain.last_coins("ETHUSDT") == ("OPEN", 1)


def test_difference_that_supervision_does_not_explain_stops_every_coin():
    with running_chain(symbols=(SYMBOL, "ETHUSDT")) as chain:
        chain.match_next()
        chain.step()
        # Same coin and side as the bot's own order, so it could be a fact that is still on its way.
        chain.exchange.submit_entry(
            EntryOrder(
                "manual-order", SYMBOL, "LONG", Decimal("0.1"), Decimal("90"), Decimal("102"), Decimal("80"),
                Decimal("1"), chain.exchange.now,
            )
        )
        chain.loop.run_once()
        assert chain.portfolio().health is PortfolioHealth.LIVE
        assert chain.portfolio().health_of(SYMBOL) is PortfolioHealth.RECONCILING
        chain.loop.run_once()
        assert chain.portfolio().health is PortfolioHealth.STALE
        chain.settle()
        assert chain.last_coins("ETHUSDT")[0] == "CLOSE"


@pytest.mark.parametrize("realized", [False, True])
def test_event_that_is_not_applied_yet_stops_its_coin_and_a_result_stops_every_coin(realized):
    """v1.2.20 sections 1.2 and 2.3: an unapplied result may change the daily limit of every coin."""

    with running_chain(symbols=(SYMBOL, "ETHUSDT")) as chain:
        chain.match_next()
        chain.step()
        chain.exchange.on_candle(symbol=SYMBOL, candle=_candle(chain, low="98.9"))
        if realized:
            chain.loop.run_once()
            chain.exchange.on_candle(symbol=SYMBOL, candle=_candle(chain, low="100", high="103"))
        chain.loop._pump.supervise()
        chain.query(
            "UPDATE triggertrade_outbox_messages SET available_at = now() + interval '1 hour'"
            " WHERE message_type = 'ORDER_EVENT' AND status = 'PENDING' RETURNING message_id"
        )
        # The single candles moved the clock off the 5-minute grid; the next cutoff is the match.
        later = chain.exchange.now + STEP
        chain.situations.matches.add(("ETHUSDT", later - timedelta(minutes=later.minute % 5)))
        chain.step()
        assert chain.portfolio().health is PortfolioHealth.LIVE
        assert chain.portfolio().health_of(SYMBOL) is not PortfolioHealth.LIVE
        if realized:
            assert sum(chain.exchange.create_calls.values()) == 1
            assert chain.last_coins("ETHUSDT")[0] == "CLOSE"
        else:
            assert sum(chain.exchange.create_calls.values()) == 2

        chain.query("UPDATE triggertrade_outbox_messages SET available_at = now() RETURNING message_id")
        chain.settle()
        assert chain.portfolio().health_of(SYMBOL) is PortfolioHealth.LIVE


def test_waiting_entry_without_a_set_record_is_not_sent(monkeypatch):
    with running_chain() as chain:
        _waiting_entry(chain, monkeypatch)
        with PostgresUnitOfWork(chain.factory) as uow, uow.connection.cursor() as cursor:
            cursor.execute("DELETE FROM triggertrade_owner_state_records WHERE state_type = 'SET_ENTRY_CHECK'")
        chain.settle()
        _ended_without_an_order(chain, "SITUATION_UNAVAILABLE")


def test_authorized_entry_waits_for_the_confirmed_account_after_a_restart(monkeypatch):
    with running_chain() as chain:
        original = chain.loop._pump.submit_ready

        def crash(**arguments):
            if chain.ledgers():
                raise ProcessCrash
            return original(**arguments)

        monkeypatch.setattr(chain.loop._pump, "submit_ready", crash)
        chain.match_next()
        with pytest.raises(ProcessCrash):
            chain.step()
        assert chain.ledgers()[0].state == "READY_TO_SUBMIT"

        chain.restart()
        report = chain.loop.run_once()
        assert [item.rpartition(":")[2] for item in report.waiting] == ["ACCOUNT_NOT_CONFIRMED"]
        assert chain.ledgers()[0].state == "READY_TO_SUBMIT"
        assert not chain.exchange.create_calls
        assert chain.portfolio().global_buckets.committed_tranches == 1

        chain.settle()
        assert chain.ledgers()[0].state == "PENDING_ENTRY"
        assert list(chain.exchange.create_calls.values()) == [1]


def test_cycle_without_supervision_confirms_and_creates_nothing(monkeypatch):
    with running_chain() as chain:
        chain.match_next()
        chain.restart()
        original = chain.loop._pump.supervise

        def broken():
            raise OperationalError("connection lost")

        monkeypatch.setattr(chain.loop._pump, "supervise", broken)
        for _ in range(2):
            report = chain.loop.run_once()
            assert not report.messages
            assert chain.portfolio().health is PortfolioHealth.STALE
        monkeypatch.setattr(chain.loop._pump, "supervise", original)
        chain.settle()
        assert chain.loop.blocked_reason is None
        assert chain.portfolio().health is PortfolioHealth.LIVE


def test_acceptance_that_arrives_after_the_attempt_was_ended_is_not_lost(monkeypatch):
    """The venue margin of the adapter was wrong: the order exists although it was proven absent."""

    with running_chain() as chain:
        original = chain.exchange.submit_entry

        def submit(order: EntryOrder):
            first = chain.loop
            other = chain.restart()
            later = chain.exchange.now + timedelta(seconds=10)
            chain.exchange.set_price(symbol=SYMBOL, price=Decimal("100"), at=later)
            for _ in range(6):
                other.run_once()
            assert chain.ledgers()[0].state == "SUBMISSION_FAILED"
            assert chain.portfolio().health is PortfolioHealth.LIVE
            chain.loop = first
            return original(replace(order, requested_at=later))

        monkeypatch.setattr(chain.exchange, "submit_entry", submit)
        chain.match_next()
        chain.step()
        assert chain.ledgers()[0].state == "MANUAL_INTERVENTION_REQUIRED"
        assert chain.portfolio().health_of(SYMBOL) is not PortfolioHealth.LIVE
        assert chain.last_coins()[0] == "CLOSE"


def test_error_text_of_the_exchange_is_never_stored_or_logged(monkeypatch, caplog):
    with running_chain() as chain:
        def leak(**_):
            raise RuntimeError("private-marker")

        monkeypatch.setattr(chain.exchange, "hard_facts", leak)
        chain.match_next()
        chain.step()
        assert chain.loop.blocked_reason is None
        assert chain.exchange._orders == {}
        assert "RuntimeError@" in caplog.text
        assert "private-marker" not in caplog.text
        assert "private-marker" not in str(chain.heartbeats.records)


def test_lost_heartbeat_does_not_stop_supervision(monkeypatch):
    with running_chain() as chain:
        chain.match_next()
        chain.step()

        def broken(heartbeat):
            raise RuntimeError("status store is unavailable")

        monkeypatch.setattr(chain.heartbeats, "record_heartbeat", broken)
        chain.exchange.on_candle(symbol=SYMBOL, candle=_candle(chain, low="98.9"))
        chain.loop.run_once()
        assert chain.ledgers()[0].state == "OPEN"


def test_condition_that_failed_during_downtime_still_cancels_the_entry():
    with running_chain() as chain:
        chain.match_next()
        chain.step()
        placed_at = chain.exchange.now
        chain.situations.btc_score_at[placed_at + STEP] = "-0.8"
        chain.exchange.set_price(symbol=SYMBOL, price=Decimal("100"), at=placed_at + 3 * STEP)
        chain.restart()
        chain.settle()
        assert chain.ledgers()[0].state == "CANCELLED_ZERO_FILL"


def test_present_market_is_checked_before_the_missed_cutoffs():
    with running_chain() as chain:
        chain.match_next()
        chain.step()
        later = chain.exchange.now + 12 * STEP
        chain.situations.btc_score_at[later] = "-0.8"
        chain.exchange.set_price(symbol=SYMBOL, price=Decimal("100"), at=later)
        chain.restart()
        for _ in range(3):
            chain.loop.run_once()
        assert chain.ledgers()[0].state == "CANCELLED_ZERO_FILL"


@pytest.mark.parametrize(("first_score", "signals"), [("-0.8", 1), (None, 2)])
def test_slow_cancel_keeps_one_signal_per_cause_and_does_not_block_the_loop(monkeypatch, first_score, signals):
    with running_chain() as chain:
        chain.match_next()
        chain.step()
        cancel = chain.exchange.cancel_entry
        monkeypatch.setattr(chain.exchange, "cancel_entry", lambda **_: None)
        chain.situations.btc_score = first_score
        chain.exchange.set_price(symbol=SYMBOL, price=Decimal("100"), at=chain.exchange.now + 3 * STEP)
        chain.restart()
        chain.settle()
        chain.situations.btc_score = "-0.8"
        chain.step()
        chain.step()
        assert chain.loop.blocked_reason is None
        assert chain.ledgers()[0].state == "CANCEL_PENDING"

        monkeypatch.setattr(chain.exchange, "cancel_entry", cancel)
        chain.settle()
        assert chain.ledgers()[0].state == "CANCELLED_ZERO_FILL"
        assert chain.query(
            "SELECT count(*) FROM triggertrade_outbox_messages WHERE message_type = 'ORDER_CANCEL_SIGNAL'"
        ) == [(signals,)]


def test_capital_of_an_accepted_order_counts_against_the_global_cap():
    # 6 % of 1000 is 60: one tranche of 50 fits, a second one does not.
    with running_chain(symbols=(SYMBOL, "ETHUSDT"), max_capital_in_positions_pct=Decimal("0.06")) as chain:
        chain.match_next()
        chain.match_next(symbol="ETHUSDT")
        chain.step()
        assert sum(chain.exchange.create_calls.values()) == 1
        assert Decimal(chain.portfolio().global_buckets.reserved_committed_capital) < 60
        assert chain.last_coins("ETHUSDT")[0] == "CLOSE"

        # The same capital still counts once it is filled.
        chain.step(low="98.9", symbol=SYMBOL)
        chain.step(low="98.9", symbol="ETHUSDT")
        assert chain.last_coins("ETHUSDT")[0] == "CLOSE"
        assert sum(chain.exchange.create_calls.values()) == 1


def test_cooldown_waits_for_the_proof_of_the_acceptance_time(monkeypatch):
    with running_chain() as chain:
        original = chain.exchange.observe
        monkeypatch.setattr(chain.exchange, "observe", lambda **order: replace(original(**order), acceptance=None))
        chain.match_next()
        chain.step()
        chain.step()
        chain.step()
        assert chain.ledgers()[0].state == "PENDING_ENTRY"
        assert chain.last_coins()[0] == "CLOSE"

        monkeypatch.setattr(chain.exchange, "observe", original)
        chain.settle()
        # The five minutes count from the acceptance, not from the moment it was proven.
        assert chain.last_coins()[0] == "OPEN"


def test_disabled_coin_is_closed_and_its_waiting_approval_gets_no_capital(monkeypatch):
    with running_chain(symbols=(SYMBOL, "ETHUSDT")) as chain:
        coins = chain.configuration.rules.draft.coins
        assert chain.last_coins("ETHUSDT")[0] == "OPEN"
        chain.use_rules(coins=tuple(replace(item, enabled=item.symbol == SYMBOL) for item in coins))
        chain.match_next(symbol="ETHUSDT")
        chain.step()
        assert chain.last_coins("ETHUSDT")[0] == "CLOSE"
        assert not chain.exchange.create_calls
        with PostgresUnitOfWork(chain.factory) as uow:
            portfolio = chain.loop._portfolio(uow.connection)
            at = chain.exchange.now.isoformat()
            assert portfolio.grant_policy(symbol="ETHUSDT", at=at) is None
            assert portfolio.booking_policy(symbol="ETHUSDT", at=at) is None
            assert portfolio.grant_policy(symbol=SYMBOL, at=at) is not None


def test_coin_enabled_later_joins_the_existing_portfolio():
    with running_chain(symbols=(SYMBOL, "ETHUSDT"), only_enabled=SYMBOL) as chain:
        coins = chain.configuration.rules.draft.coins
        assert {item.symbol for item in chain.portfolio().coins} == {SYMBOL}
        chain.use_rules(coins=tuple(replace(item, enabled=True) for item in coins))
        chain.settle()
        assert chain.portfolio().health is PortfolioHealth.LIVE
        assert chain.last_coins("ETHUSDT") == ("OPEN", 1)


def test_rules_that_forbid_one_direction_are_refused():
    with running_chain() as chain:
        with pytest.raises(ValueError, match="both directions"):
            chain.use_rules(direction_mode=DirectionMode.LONG_ONLY)


@pytest.mark.parametrize("part", range(CRASH_PARTS))
def test_crash_after_any_commit_gives_the_same_trade_or_none(monkeypatch, part):
    """Stop the process after each commit in turn.

    The books must not change. The only other allowed outcome is no trade at all: whatever waits for
    a grant or a booking during the restart is refused, because the account is not confirmed yet.
    A stop between the dispatch cutpoint and the create call also ends without a trade: the order is
    proven absent and is never sent a second time.
    """

    commits = {"left": None, "count": 0}
    leave = PostgresUnitOfWork.__exit__

    def counted_exit(self, exc_type, exc, traceback):
        result = leave(self, exc_type, exc, traceback)
        if exc_type is None and commits["left"] is not None:
            commits["count"] += 1
            if commits["count"] == commits["left"]:
                raise ProcessCrash
        return result

    monkeypatch.setattr(PostgresUnitOfWork, "__exit__", counted_exit)

    def trade(crash_after: int) -> tuple[int, tuple]:
        with running_chain() as chain:
            commits.update(left=crash_after, count=0)

            def survive(action) -> None:
                try:
                    action()
                except ProcessCrash:
                    chain.restart()
                    chain.query("UPDATE triggertrade_outbox_messages SET lock_expires_at = now() RETURNING 1")
                    chain.settle()

            chain.match_next()
            survive(chain.step)
            survive(lambda: chain.step(low="98.9"))
            survive(lambda: chain.step(high="103"))
            used = commits["count"]
            commits["left"] = None
            chain.settle()
            outcome = (
                [(item.state, item.reason_code) for item in chain.ledgers()],
                chain.cycles(),
                tuple(chain.exchange.create_calls.values()),
                Decimal(chain.day().daily_realized_pnl),
                chain.portfolio().global_buckets,
                (chain.portfolio().health, chain.portfolio().fully_confirmed),
                chain.unfinished_messages(),
                chain.loop.blocked_reason,
            )
            assert outcome[3] == chain.exchange.wallet_balance - 1000
            return used, outcome

    total, expected = trade(-1)
    assert expected[:3] == ([("CLOSED", None)], 1, (1,))
    no_trade = ([], 1, (), Decimal(0), *expected[4:])
    never_sent = ([("SUBMISSION_FAILED", "ORDER_NOT_CREATED")], *no_trade[1:])
    stopped_at_cutpoint = []
    for crash_after in range(1 + part, total + 1, CRASH_PARTS):
        _, outcome = trade(crash_after)
        if outcome == never_sent:
            stopped_at_cutpoint.append(crash_after)
        elif outcome != expected:
            assert outcome == no_trade, f"crash after commit {crash_after}"
    assert len(stopped_at_cutpoint) <= 1


def _candle(chain, *, low: str, high: str = "100"):
    from triggertrade.backtest.models import HistoricalCandle

    opened = chain.exchange.now
    return HistoricalCandle(
        symbol=SYMBOL, category="linear", timeframe="1m", open_time=opened,
        close_time=opened + timedelta(minutes=1), open=Decimal("100"), high=Decimal(high), low=Decimal(low),
        close=Decimal("100"), volume=Decimal("1"), turnover=Decimal("100"), completed=True,
    )
