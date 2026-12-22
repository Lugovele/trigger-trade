"""Demo runtime plan section 2.4: observe-only entries and account reads outside transactions."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from tests.integration.canonical_chain_support import STEP, SYMBOL, running_chain
from triggertrade.services import canonical_loop


pytest.importorskip("psycopg")


def test_observe_only_entry_ends_as_would_have_entered_and_sends_nothing():
    with running_chain() as chain:
        chain.entries_enabled = False
        chain.restart()
        chain.match_next()
        chain.step()
        chain.settle()
        (ledger,) = chain.ledgers()
        assert (ledger.state, ledger.reason_code) == ("SUBMISSION_FAILED", "CREATES_NOT_ENABLED")
        assert not chain.exchange.create_calls
        assert chain.portfolio().global_buckets.committed_tranches == 0


def test_observe_only_entry_that_a_real_create_would_refuse_waits(monkeypatch):
    with running_chain() as chain:
        chain.entries_enabled = False
        chain.restart()
        monkeypatch.setattr(chain.loop, "_create_refusal", lambda connection, ledger: "ACCOUNT_NOT_CONFIRMED")
        chain.match_next()
        chain.step()
        chain.settle()
        (ledger,) = chain.ledgers()
        assert ledger.state == "READY_TO_SUBMIT"
        assert not chain.exchange.create_calls


def test_observe_only_entry_without_venue_limits_waits(monkeypatch):
    with running_chain() as chain:
        chain.entries_enabled = False
        chain.restart()
        monkeypatch.setattr(chain.exchange, "hard_facts", lambda *, symbol: None)
        chain.match_next()
        chain.step()
        chain.settle()
        (ledger,) = chain.ledgers()
        assert ledger.state == "READY_TO_SUBMIT"
        assert not chain.exchange.create_calls


def test_observe_only_entry_a_venue_limit_forbids_ends_with_that_limit(monkeypatch):
    with running_chain() as chain:
        chain.entries_enabled = False
        chain.restart()
        original = chain.exchange.hard_facts

        def strict(*, symbol):
            facts = original(symbol=symbol)
            return None if facts is None else replace(facts, min_notional=Decimal("1000000000"))

        monkeypatch.setattr(chain.exchange, "hard_facts", strict)
        chain.match_next()
        chain.step()
        chain.settle()
        (ledger,) = chain.ledgers()
        assert (ledger.state, ledger.reason_code) == ("SUBMISSION_FAILED", "BELOW_MIN_NOTIONAL")
        assert not chain.exchange.create_calls
        assert chain.portfolio().global_buckets.committed_tranches == 0


def test_wallet_is_read_outside_every_transaction_and_a_failed_read_blocks_nothing(monkeypatch):
    with running_chain() as chain:
        depth = {"open": 0, "seen": []}
        original = canonical_loop.PostgresUnitOfWork

        class Counting(original):
            def __enter__(self):
                depth["open"] += 1
                return super().__enter__()

            def __exit__(self, *args):
                depth["open"] -= 1
                return super().__exit__(*args)

        monkeypatch.setattr(canonical_loop, "PostgresUnitOfWork", Counting)

        def failing(instant):
            depth["seen"].append(depth["open"])
            raise OSError("network down")

        monkeypatch.setattr(chain.exchange, "wallet_capital_at", failing)
        # The next accounting day needs its boundary value.
        chain.late = timedelta(days=1)
        report = None
        for _ in range(3):
            report = chain.loop.run_once()
        assert report.blocked_reason is None
        assert depth["seen"] and all(value == 0 for value in depth["seen"])


def test_cutoff_whose_market_facts_come_a_little_late_still_matches_once():
    with running_chain() as chain:
        cutoff = chain.exchange.now + STEP
        chain.match_next()
        chain.situations.inputs_late[(SYMBOL, cutoff)] = 2
        chain.step()
        chain.settle()
        tries = [item for item in chain.situations.evaluated if item == (SYMBOL, cutoff)]
        assert len(tries) == 3
        assert len(chain.ledgers()) == 1
        assert chain.loop.given_up_cutoffs() == {}


def test_cutoff_whose_market_facts_never_arrive_is_given_up_when_the_next_begins():
    with running_chain() as chain:
        cutoff = chain.exchange.now + STEP
        chain.match_next()
        chain.situations.inputs_late[(SYMBOL, cutoff)] = 1000
        chain.step()
        assert not chain.ledgers()
        chain.step()
        assert chain.loop.given_up_cutoffs() == {SYMBOL: 1}
        assert not chain.ledgers()
        later = [item for item in chain.situations.evaluated if item[0] == SYMBOL and item[1] > cutoff]
        assert later
