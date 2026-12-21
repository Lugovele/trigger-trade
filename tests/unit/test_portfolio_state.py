from __future__ import annotations

from dataclasses import replace

import pytest

from triggertrade.canonical_json import canonical_json_digest
from triggertrade.portfolio_state import (
    CoinPortfolioState,
    CommitmentBuckets,
    PortfolioHealth,
    PortfolioState,
    PortfolioStateError,
    initial_portfolio_state,
    mark_live,
    mark_reconciling,
    mark_stale,
)


NOW = "2026-09-15T00:00:00Z"


def test_portfolio_state_models_health_and_four_commitment_buckets():
    state = PortfolioState(
        portfolio_id="portfolio-main",
        revision=1,
        health=PortfolioHealth.LIVE,
        as_of=NOW,
        evidence_id="portfolio-facts-1",
        global_buckets=CommitmentBuckets(
            held_committed_capital="1.2300",
            reserved_committed_capital="2",
            filled_committed_capital="3.000000000000",
            closing_retained_committed_capital="4",
            committed_tranches=2,
        ),
        coins=(
            CoinPortfolioState(
                symbol="btcusdt",
                buckets=CommitmentBuckets(held_committed_capital="1", committed_tranches=1),
                cooldown_until=None,
            ),
        ),
    )

    payload = state.to_payload()["portfolio_state"]

    assert payload["health"] == "LIVE"
    assert payload["global"]["held_committed_capital"] == "1.23"
    assert payload["global"]["reserved_committed_capital"] == "2"
    assert payload["global"]["filled_committed_capital"] == "3"
    assert payload["global"]["closing_retained_committed_capital"] == "4"
    assert payload["coins"][0]["symbol"] == "BTCUSDT"
    assert PortfolioState.from_payload(state.to_payload()) == state


def test_portfolio_health_transitions_preserve_unresolved_local_commitments():
    initial = PortfolioState(
        portfolio_id="portfolio-main",
        revision=1,
        health=PortfolioHealth.LIVE,
        as_of=NOW,
        evidence_id="initial",
        global_buckets=CommitmentBuckets(held_committed_capital="10", committed_tranches=1),
        coins=(CoinPortfolioState(symbol="BTCUSDT", buckets=CommitmentBuckets(held_committed_capital="10")),),
    )

    reconciling = mark_reconciling(
        state=initial,
        as_of="2026-09-15T00:01:00Z",
        evidence_id="order-event-1",
        reason_code="ORDER_EVENT_RECEIVED",
    )
    stale = mark_stale(
        state=reconciling,
        as_of="2026-09-15T00:02:00Z",
        evidence_id="portfolio-data-unavailable-1",
        reason_code="PORTFOLIO_FACTS_UNAVAILABLE",
    )
    live = mark_live(
        state=stale,
        as_of="2026-09-15T00:03:00Z",
        evidence_id="portfolio-data-confirmed-1",
    )

    assert [state.health for state in (reconciling, stale, live)] == [
        PortfolioHealth.RECONCILING,
        PortfolioHealth.STALE,
        PortfolioHealth.LIVE,
    ]
    assert [state.revision for state in (reconciling, stale, live)] == [2, 3, 4]
    assert live.global_buckets.held_committed_capital == "10"
    assert live.coins[0].buckets.held_committed_capital == "10"


def test_coin_confirmation_is_separate_from_the_account_and_keeps_old_payloads():
    confirmed = CoinPortfolioState(symbol="SOLUSDT")
    assert "confirmation" not in confirmed.to_payload()
    waiting = CoinPortfolioState(
        symbol="BTCUSDT",
        health=PortfolioHealth.RECONCILING,
        unconfirmed_released_capital="50",
        unconfirmed_released_tranches=1,
    )
    assert CoinPortfolioState.from_payload(waiting.to_payload()) == waiting
    state = PortfolioState(
        portfolio_id="portfolio-1",
        revision=1,
        health=PortfolioHealth.LIVE,
        as_of="2026-12-20T00:00:00Z",
        coins=(confirmed, waiting),
    )
    assert state.health_of("SOLUSDT") is PortfolioHealth.LIVE
    assert state.health_of("BTCUSDT") is PortfolioHealth.RECONCILING
    # A coin that Portfolio does not know is not confirmed.
    assert state.health_of("ETHUSDT") is PortfolioHealth.STALE
    assert not state.fully_confirmed
    assert (state.unconfirmed_released_capital, state.unconfirmed_released_tranches) == ("50", 1)
    stale = mark_stale(state=state, as_of="2026-12-20T00:05:00Z", evidence_id="stale-1", reason_code="TEST")
    assert stale.health_of("SOLUSDT") is PortfolioHealth.STALE
    with pytest.raises(PortfolioStateError):
        CoinPortfolioState(symbol="SOLUSDT", unconfirmed_released_tranches=1)


def test_portfolio_state_digest_is_stable_after_round_trip_reconstruction():
    state = mark_reconciling(
        state=initial_portfolio_state(portfolio_id="portfolio-main", as_of=NOW),
        as_of="2026-09-15T00:01:00Z",
        evidence_id="order-event-1",
        reason_code="ORDER_EVENT_RECEIVED",
    )

    reconstructed = PortfolioState.from_payload(state.to_payload())

    assert canonical_json_digest(state.to_payload()) == canonical_json_digest(reconstructed.to_payload())


def test_portfolio_state_rejects_invalid_numeric_and_duplicate_coin_state():
    with pytest.raises(PortfolioStateError, match="held_committed_capital"):
        CommitmentBuckets(held_committed_capital="-1")
    with pytest.raises(PortfolioStateError, match="committed_tranches"):
        CommitmentBuckets(committed_tranches=1.5)
    with pytest.raises(PortfolioStateError, match="committed_tranches"):
        CommitmentBuckets.from_payload(
            {
                "held_committed_capital": "0",
                "reserved_committed_capital": "0",
                "filled_committed_capital": "0",
                "closing_retained_committed_capital": "0",
                "committed_tranches": 1.5,
            }
        )
    with pytest.raises(PortfolioStateError, match="revision"):
        PortfolioState(portfolio_id="portfolio-main", revision=1.5, health=PortfolioHealth.LIVE, as_of=NOW)
    fractional_revision_payload = initial_portfolio_state(portfolio_id="portfolio-main", as_of=NOW).to_payload()
    fractional_revision_payload["portfolio_state"]["revision"] = 1.5
    with pytest.raises(PortfolioStateError, match="revision"):
        PortfolioState.from_payload(fractional_revision_payload)
    with pytest.raises(PortfolioStateError, match="coin symbols must be unique"):
        PortfolioState(
            portfolio_id="portfolio-main",
            revision=1,
            health=PortfolioHealth.LIVE,
            as_of=NOW,
            coins=(CoinPortfolioState(symbol="BTCUSDT"), CoinPortfolioState(symbol="btcusdt")),
        )


def _live_with(*coins: CoinPortfolioState) -> PortfolioState:
    return PortfolioState(
        portfolio_id="portfolio-main", revision=1, health=PortfolioHealth.LIVE, as_of=NOW, coins=coins
    )


def test_coin_stopped_by_a_problem_reserves_its_whole_allocation_until_confirmed():
    # v1.2.20 section 2.1: the larger of its committed capital and its allocation counts.
    coin = CoinPortfolioState(
        symbol="SOLUSDT",
        buckets=CommitmentBuckets(held_committed_capital="20", committed_tranches=1),
        cooldown_until=None,
        health=PortfolioHealth.RECONCILING,
        problem_reason="SUBMISSION_OUTCOME_UNKNOWN",
        problem_capital="50",
        problem_tranches=2,
    )
    state = _live_with(coin, CoinPortfolioState(symbol="ETHUSDT", cooldown_until=None))

    assert state.unconfirmed_released_capital == "30"
    assert state.unconfirmed_released_tranches == 1
    assert state.problem_coins == ("SOLUSDT",)
    assert state.health_of("ETHUSDT") is PortfolioHealth.LIVE
    assert PortfolioState.from_payload(state.to_payload()) == state

    larger = replace(coin, buckets=CommitmentBuckets(held_committed_capital="70", committed_tranches=3))
    assert _live_with(larger).unconfirmed_released_capital == "0"
    assert _live_with(larger).unconfirmed_released_tranches == 0


@pytest.mark.parametrize(
    "fields",
    [
        {"health": PortfolioHealth.LIVE, "problem_reason": "X"},
        {"health": PortfolioHealth.RECONCILING, "problem_capital": "5"},
        {"health": PortfolioHealth.RECONCILING, "problem_tranches": 1},
        {"health": PortfolioHealth.RECONCILING, "problem_reason": ""},
    ],
)
def test_problem_fields_are_only_valid_together_and_on_an_unconfirmed_coin(fields):
    with pytest.raises(PortfolioStateError):
        CoinPortfolioState(symbol="SOLUSDT", cooldown_until=None, **fields)
