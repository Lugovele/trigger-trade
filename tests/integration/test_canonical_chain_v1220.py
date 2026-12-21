"""Methodology v1.2.20: late market data, per-coin problems and the owner's messages."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from tests.integration.canonical_chain_support import STEP, SYMBOL, running_chain
from triggertrade.execution.canonical_port import EntryOrder, OrderObservation, OrderPresence
from triggertrade.execution.simulated_exchange import SimulatedFault
from triggertrade.persistence import PostgresUnitOfWork
from triggertrade.persistence.lifecycle_set_sync_store import LifecycleSetSyncStore
from triggertrade.portfolio_state import PortfolioHealth


pytest.importorskip("psycopg")

_LATE = timedelta(seconds=61)


def _match_with_missing_data(chain, *, cutoffs: int = 1, arrives: bool = False) -> None:
    first = chain.exchange.now + STEP
    for index in range(cutoffs):
        chain.situations.missing.add(first + index * STEP)
        if arrives:
            chain.situations.arrives.add(first + index * STEP)
    chain.match_next()
    chain.step()


def _deferrals(chain) -> int:
    return chain.query(
        "SELECT count(*) FROM triggertrade_owner_state_records WHERE state_type = 'SET_ENTRY_CHECK_DEFERRAL'"
    )[0][0]


def _waited(chain) -> set[str]:
    return {item.metadata.get("waiting", "").rpartition(":")[2] for item in chain.heartbeats.records}


def test_entry_waits_for_late_data_and_sends_nothing_meanwhile():
    with running_chain() as chain:
        _match_with_missing_data(chain)
        assert chain.ledgers()[0].state == "READY_TO_SUBMIT"
        assert not chain.exchange.create_calls
        assert "SITUATION_DATA_LATE" in _waited(chain)
        # Requested again, at most three times.
        assert 1 <= len(chain.situations.refreshed) <= 3
        assert _deferrals(chain) == 0


def test_data_that_arrives_on_a_new_request_is_used_at_once():
    with running_chain() as chain:
        _match_with_missing_data(chain, arrives=True)
        assert chain.ledgers()[0].state == "PENDING_ENTRY"
        assert list(chain.exchange.create_calls.values()) == [1]
        assert _deferrals(chain) == 0


def test_deferred_cutoff_is_not_sent_and_the_next_valid_cutoff_sends_once():
    with running_chain() as chain:
        _match_with_missing_data(chain)
        chain.late = _LATE
        chain.settle()
        assert _deferrals(chain) == 1
        assert chain.ledgers()[0].state == "READY_TO_SUBMIT"
        assert not chain.exchange.create_calls
        assert "SITUATION_DEFERRED" in _waited(chain)

        chain.late = timedelta(0)
        chain.step()
        assert chain.ledgers()[0].state == "PENDING_ENTRY"
        assert list(chain.exchange.create_calls.values()) == [1]


def test_two_deferred_cutoffs_in_a_row_end_the_entry_without_an_order():
    with running_chain() as chain:
        _match_with_missing_data(chain, cutoffs=2)
        chain.late = _LATE
        chain.settle()
        chain.late = timedelta(0)
        chain.step()
        chain.late = _LATE
        chain.settle()
        (ledger,) = chain.ledgers()
        assert (ledger.state, ledger.reason_code) == ("SUBMISSION_FAILED", "SITUATION_UNAVAILABLE")
        assert not chain.exchange.create_calls
        assert _deferrals(chain) == 1
        assert chain.portfolio().global_buckets.committed_tranches == 0


def test_deferral_count_survives_a_restart():
    with running_chain() as chain:
        _match_with_missing_data(chain, cutoffs=2)
        chain.late = _LATE
        chain.settle()
        chain.restart()
        chain.late = timedelta(0)
        chain.step()
        chain.late = _LATE
        chain.settle()
        assert chain.ledgers()[0].reason_code == "SITUATION_UNAVAILABLE"
        assert not chain.exchange.create_calls


def test_missing_data_never_cancels_a_placed_order_and_it_is_checked_later():
    with running_chain() as chain:
        chain.match_next()
        chain.step()
        assert chain.ledgers()[0].state == "PENDING_ENTRY"
        missing = chain.exchange.now + STEP
        chain.situations.missing.add(missing)
        chain.situations.btc_score_at[missing] = "-0.8"
        chain.step()
        chain.late = _LATE
        chain.settle()
        assert chain.ledgers()[0].state == "PENDING_ENTRY"
        assert not chain.exchange.cancel_calls

        # The exact data of that cutoff arrives: it is checked, and its failed condition cancels.
        chain.situations.missing.discard(missing)
        chain.late = timedelta(0)
        chain.step()
        assert chain.ledgers()[0].state == "CANCELLED_ZERO_FILL"


def test_owner_gets_one_message_when_a_placed_order_cannot_be_checked():
    with running_chain() as chain:
        chain.match_next()
        chain.step()
        first = chain.exchange.now + STEP
        for index in range(4):
            chain.situations.missing.add(first + index * STEP)
        for _ in range(4):
            chain.late = timedelta(0)
            chain.step()
            chain.late = _LATE
            chain.settle()
        assert chain.ledgers()[0].state == "PENDING_ENTRY"
        assert not chain.exchange.cancel_calls
        assert [item["title"] for item in chain.messages] == ["Ордер на вход не проверяется"]
        assert SYMBOL in chain.messages[0]["body"]


def test_unknown_outcome_of_one_coin_does_not_stop_another_coin():
    with running_chain(symbols=(SYMBOL, "ETHUSDT")) as chain:
        chain.exchange.queue_fault(SimulatedFault.TIMEOUT_BEFORE_ACCEPT)
        chain.match_next()
        chain.match_next(symbol="ETHUSDT")
        chain.step()
        assert chain.portfolio().health is PortfolioHealth.LIVE
        # The other coin is sent in the same cycle; each has one create call.
        assert sum(chain.exchange.create_calls.values()) == 2
        assert chain.portfolio().health_of(SYMBOL) is PortfolioHealth.RECONCILING
        states = {item.identity["symbol"]: item.state for item in chain.ledgers()}
        assert states["ETHUSDT"] == "PENDING_ENTRY"


def test_account_that_is_unreadable_once_is_read_again_in_the_same_cycle(monkeypatch):
    with running_chain(symbols=(SYMBOL, "ETHUSDT")) as chain:
        original, calls = chain.exchange.snapshot, []

        def flaky():
            calls.append(1)
            return None if len(calls) % 2 else original()

        monkeypatch.setattr(chain.exchange, "snapshot", flaky)
        chain.match_next()
        chain.step()
        assert chain.portfolio().fully_confirmed
        assert chain.ledgers()[0].state == "PENDING_ENTRY"
        assert len(calls) >= 2
        assert chain.last_coins("ETHUSDT")[0] == "OPEN"


def test_position_the_bot_cannot_explain_stops_the_account_and_tells_the_owner_once():
    with running_chain(symbols=(SYMBOL, "ETHUSDT")) as chain:
        # A side on which the bot has no order of its own.
        chain.exchange.submit_entry(
            EntryOrder(
                "manual-order", "ETHUSDT", "SHORT", Decimal("0.1"), Decimal("101"), Decimal("98"), Decimal("102"),
                Decimal("1"), chain.exchange.now,
            )
        )
        chain.settle()
        chain.step()
        assert chain.portfolio().health is PortfolioHealth.STALE
        assert {chain.last_coins(symbol)[0] for symbol in chain.symbols} == {"CLOSE"}
        assert [item["title"] for item in chain.messages] == ["Новые входы остановлены"]
        body = chain.messages[0]["body"]
        assert "ETHUSDT" in body
        assert "manual-order" not in body


def test_daily_limit_counts_the_worst_case_of_a_stopped_coin_without_latching(monkeypatch):
    # 0.0005 of 1000 is 0.5; a stop-out of the open SOL position would lose slightly more.
    with running_chain(symbols=(SYMBOL, "ETHUSDT"), daily_loss_limit_pct=Decimal("0.0005")) as chain:
        chain.match_next()
        chain.step()
        chain.step(low="98.9")
        assert chain.ledgers()[0].state == "OPEN"
        original = chain.exchange.observe

        def unreadable(*, symbol, client_order_id):
            if symbol == SYMBOL:
                return OrderObservation(OrderPresence.UNKNOWN, chain.exchange.now, reason_code="TEST_OUTAGE")
            return original(symbol=symbol, client_order_id=client_order_id)

        monkeypatch.setattr(chain.exchange, "observe", unreadable)
        chain.step()
        assert chain.portfolio().health is PortfolioHealth.LIVE
        assert chain.portfolio().problem_coins == (SYMBOL,)
        with PostgresUnitOfWork(chain.factory) as uow:
            gate = chain.loop._portfolio(uow.connection).entry_loss_gate(
                at=chain.exchange.now.isoformat().replace("+00:00", "Z")
            )
        assert (gate.blocked, gate.reason_code, gate.latched) == (True, "DAILY_LOSS_WORST_CASE", False)
        chain.match_next(symbol="ETHUSDT")
        chain.step()
        assert chain.last_coins("ETHUSDT")[0] == "CLOSE"
        assert sum(chain.exchange.create_calls.values()) == 1
        assert not chain.day().daily_loss_latched

        monkeypatch.setattr(chain.exchange, "observe", original)
        chain.settle()
        assert chain.portfolio().fully_confirmed
        assert not chain.day().daily_loss_latched
        # Once the coin is confirmed only posted results count: the other coin enters.
        states = {item.identity["symbol"]: item.state for item in chain.ledgers()}
        assert states["ETHUSDT"] == "PENDING_ENTRY"
        assert sum(chain.exchange.create_calls.values()) == 2


def test_foreign_side_of_a_coin_that_waits_still_stops_the_account(monkeypatch):
    """Only the bot's own side of a coin that waits is excused, never the whole coin."""

    with running_chain(symbols=(SYMBOL, "ETHUSDT")) as chain:
        chain.match_next()
        chain.step()
        original = chain.exchange.observe

        def unreadable(*, symbol, client_order_id):
            if symbol == SYMBOL:
                return OrderObservation(OrderPresence.UNKNOWN, chain.exchange.now, reason_code="TEST_OUTAGE")
            return original(symbol=symbol, client_order_id=client_order_id)

        monkeypatch.setattr(chain.exchange, "observe", unreadable)
        chain.step()
        assert chain.portfolio().problem_coins == (SYMBOL,)
        chain.exchange.submit_entry(
            EntryOrder(
                "manual-order", SYMBOL, "SHORT", Decimal("0.1"), Decimal("101"), Decimal("98"), Decimal("102"),
                Decimal("1"), chain.exchange.now,
            )
        )
        chain.step()
        assert chain.portfolio().health is PortfolioHealth.STALE
        assert chain.last_coins("ETHUSDT")[0] == "CLOSE"
        assert [item["title"] for item in chain.messages] == ["Новые входы остановлены"]
        assert "SHORT" in chain.messages[0]["body"]


def test_requests_for_missing_data_of_a_placed_order_stay_bounded():
    with running_chain() as chain:
        chain.match_next()
        chain.step()
        first = chain.exchange.now + STEP
        for index in range(8):
            chain.situations.missing.add(first + index * STEP)
        for _ in range(8):
            chain.late = timedelta(0)
            chain.step()
            chain.late = _LATE
            before = len(chain.situations.refreshed)
            report = chain.loop.run_once()
            # The present cutoff and at most one open one.
            assert len(chain.situations.refreshed) - before <= 2
            chain.settle()
        per_cutoff = {}
        for _, cutoff in chain.situations.refreshed:
            per_cutoff[cutoff] = per_cutoff.get(cutoff, 0) + 1
        assert max(per_cutoff.values()) <= 6
        assert chain.ledgers()[0].state == "PENDING_ENTRY"
        assert not chain.exchange.cancel_calls
        assert report is not None


def test_order_of_a_create_call_without_an_answer_stops_only_its_coin(monkeypatch):
    """The account already shows the order while its lookup gives no answer: it is the bot's own side."""

    with running_chain(symbols=(SYMBOL, "ETHUSDT")) as chain:
        original = chain.exchange.observe

        def unreadable(*, symbol, client_order_id):
            if symbol == SYMBOL:
                return OrderObservation(OrderPresence.UNKNOWN, chain.exchange.now, reason_code="TEST_OUTAGE")
            return original(symbol=symbol, client_order_id=client_order_id)

        monkeypatch.setattr(chain.exchange, "observe", unreadable)
        chain.exchange.queue_fault(SimulatedFault.TIMEOUT_AFTER_ACCEPT)
        chain.match_next()
        chain.step()
        chain.step()
        assert chain.exchange.snapshot().exposures
        assert chain.portfolio().health is PortfolioHealth.LIVE
        assert chain.portfolio().health_of(SYMBOL) is not PortfolioHealth.LIVE
        assert chain.last_coins("ETHUSDT")[0] == "OPEN"
        assert not chain.messages


def test_failed_attempt_counts_as_the_bots_own_only_for_one_hour(monkeypatch):
    """An order of a create call recorded as failed that turns up later than the window is not the bot's."""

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

        chain.late = timedelta(hours=1, minutes=1)
        monkeypatch.setattr(chain.exchange, "observe", original)
        chain.settle()
        assert chain.ledgers()[0].state == "SUBMISSION_FAILED"
        assert chain.portfolio().health is not PortfolioHealth.LIVE
        assert [item["title"] for item in chain.messages] == ["Новые входы остановлены"]


def test_coin_stopped_before_the_day_had_its_base_gets_its_whole_reserve(monkeypatch):
    with running_chain(symbols=(SYMBOL, "ETHUSDT")) as chain:
        chain.step()
        at = chain.exchange.now.isoformat()
        with PostgresUnitOfWork(chain.factory) as uow:
            portfolio = chain.loop._portfolio(uow.connection)
            with monkeypatch.context() as patch:
                patch.setattr(type(portfolio), "_allocation", lambda self, **_: Decimal("0"))
                portfolio.stop_coin(symbol=SYMBOL, at=at, reason_code="TEST")
        coin = next(item for item in chain.portfolio().coins if item.symbol == SYMBOL)
        assert Decimal(coin.problem_capital) == 0

        with PostgresUnitOfWork(chain.factory) as uow:
            chain.loop._portfolio(uow.connection)._refresh_problem_reserves(at=at)
        coin = next(item for item in chain.portfolio().coins if item.symbol == SYMBOL)
        assert Decimal(coin.problem_capital) > 0
        assert coin.problem_reason == "TEST"


def test_open_cutoffs_whose_requests_are_used_up_take_turns():
    """Old cutoffs without data never hold back a newer one whose data has arrived."""

    with running_chain() as chain:
        chain.match_next()
        chain.step()
        first = chain.exchange.now + STEP
        cutoffs = [first + index * STEP for index in range(6)]
        chain.situations.missing.update(cutoffs)
        for _ in cutoffs:
            chain.late = timedelta(0)
            chain.step()
            chain.late = _LATE
            chain.settle()
        # Data of the newest open cutoff arrives late, after every request was used up.
        chain.situations.missing.discard(cutoffs[-1])
        chain.settle()
        with PostgresUnitOfWork(chain.factory) as uow:
            (item,) = LifecycleSetSyncStore(uow.connection).list_pending()
            remaining = chain.loop._chain(uow.connection).open_pending_cutoffs(placed=item.payload)
        assert cutoffs[-1] not in remaining
        assert set(remaining) == set(cutoffs[:-1])
        assert not chain.exchange.cancel_calls


def test_entry_whose_cutoffs_are_a_day_old_after_a_long_stop_still_ends():
    with running_chain() as chain:
        _match_with_missing_data(chain, cutoffs=2)
        assert chain.ledgers()[0].state == "READY_TO_SUBMIT"
        before = len(chain.situations.refreshed)
        # The loop did not run for more than a day; both waiting cutoffs are now older than a day.
        # Like a restart, the stop may repeat the requests once; after it they stay bounded.
        chain.late = timedelta(days=1) + _LATE
        chain.settle()
        (ledger,) = chain.ledgers()
        assert (ledger.state, ledger.reason_code) == ("SUBMISSION_FAILED", "SITUATION_UNAVAILABLE")
        assert not chain.exchange.create_calls
        requests: dict = {}
        for _, cutoff in chain.situations.refreshed[before:]:
            requests[cutoff] = requests.get(cutoff, 0) + 1
        assert requests and max(requests.values()) <= 3
