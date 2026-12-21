from __future__ import annotations

import pytest

from triggertrade.portfolio_commitments import (
    PortfolioCommitmentError,
    closing_commitment,
    entry_commitment,
    hold_commitment,
    mark_coin_unconfirmed,
    released_commitment,
)
from triggertrade.portfolio_state import CoinPortfolioState, PortfolioHealth, PortfolioState


HOLD = hold_commitment(tranche_id="tranche-1", symbol="solusdt", approved_capital="100", approved_quantity="3")


def _split(commitment) -> tuple[str, str, str, str]:
    return commitment.held, commitment.reserved, commitment.filled, commitment.closing_retained


def test_capital_moves_from_the_hold_to_the_order_to_the_position():
    assert _split(HOLD) == ("100", "0", "0", "0")
    assert _split(entry_commitment(HOLD, filled_quantity="0", remaining_quantity="3")) == ("0", "100", "0", "0")
    assert _split(entry_commitment(HOLD, filled_quantity="3", remaining_quantity="0")) == ("0", "0", "100", "0")


def test_partial_fill_never_frees_or_invents_capital():
    partial = entry_commitment(HOLD, filled_quantity="1", remaining_quantity="2")
    assert partial.total == 100
    assert partial.filled.startswith("33.33") and partial.reserved.startswith("66.66")


def test_close_basis_decides_the_capital_even_if_the_older_remainder_event_is_missing():
    partial = entry_commitment(HOLD, filled_quantity="1", remaining_quantity="2")
    after_cancel = entry_commitment(partial, filled_quantity="1", remaining_quantity="0")
    expected = closing_commitment(after_cancel, quantity_basis="1")
    assert closing_commitment(partial, quantity_basis="1") == expected
    assert closing_commitment(HOLD, quantity_basis="1") == expected

    with pytest.raises(PortfolioCommitmentError, match="frozen"):
        closing_commitment(expected, quantity_basis="2")
    with pytest.raises(PortfolioCommitmentError, match="keeps its whole"):
        entry_commitment(expected, filled_quantity="1", remaining_quantity="0")


def test_released_capital_is_never_taken_again():
    released = released_commitment(HOLD)
    assert released.total == 0 and not released.slot_committed
    with pytest.raises(PortfolioCommitmentError, match="released"):
        entry_commitment(released, filled_quantity="1", remaining_quantity="0")


def test_what_several_events_release_adds_up_until_the_coin_is_confirmed():
    state = PortfolioState(
        portfolio_id="portfolio-1",
        revision=1,
        health=PortfolioHealth.LIVE,
        as_of="2026-12-20T00:00:00Z",
        coins=(CoinPortfolioState(symbol="SOLUSDT"), CoinPortfolioState(symbol="ETHUSDT")),
    )
    accepted = entry_commitment(HOLD, filled_quantity="0", remaining_quantity="3")
    state = mark_coin_unconfirmed(state, before=HOLD, after=accepted)
    assert (state.unconfirmed_released_capital, state.unconfirmed_released_tranches) == ("0", 0)
    for _ in range(2):
        state = mark_coin_unconfirmed(state, before=accepted, after=released_commitment(accepted))
    assert (state.unconfirmed_released_capital, state.unconfirmed_released_tranches) == ("200", 2)
    assert state.health_of("SOLUSDT") is PortfolioHealth.RECONCILING
    assert state.health_of("ETHUSDT") is PortfolioHealth.LIVE


def test_coin_problem_keeps_the_first_reason_and_the_largest_reserve():
    from triggertrade.portfolio_commitments import mark_coin_problem
    from triggertrade.portfolio_state import CoinPortfolioState, PortfolioHealth, PortfolioState

    state = PortfolioState(
        portfolio_id="portfolio-main",
        revision=1,
        health=PortfolioHealth.LIVE,
        as_of="2026-09-15T00:00:00Z",
        coins=(
            CoinPortfolioState(symbol="SOLUSDT", cooldown_until=None),
            CoinPortfolioState(symbol="ETHUSDT", cooldown_until=None),
        ),
    )
    first = mark_coin_problem(
        state, symbol="solusdt", reason_code="ORDER_FACTS_UNAVAILABLE", allocation_capital="50", allocation_tranches=2
    )
    second = mark_coin_problem(
        first, symbol="SOLUSDT", reason_code="LATE_ORDER_FOUND", allocation_capital="40", allocation_tranches=3
    )
    sol, eth = second.coins
    assert (sol.health, sol.problem_reason, sol.problem_capital, sol.problem_tranches) == (
        PortfolioHealth.RECONCILING, "ORDER_FACTS_UNAVAILABLE", "50", 3
    )
    assert eth.health is PortfolioHealth.LIVE and eth.problem_reason is None
