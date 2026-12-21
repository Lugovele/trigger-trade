"""Per-tranche own-capital commitment and its contribution to Portfolio buckets."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from fractions import Fraction
from typing import Any

from triggertrade.numeric_policy import canonical_decimal_text, parse_decimal_text, qcapital_ceil, qcapital_floor
from triggertrade.portfolio_state import CommitmentBuckets, PortfolioHealth, PortfolioState


class PortfolioCommitmentError(ValueError):
    """Raised when a tranche commitment would become inconsistent."""


@dataclass(frozen=True)
class TrancheCommitment:
    """Approved capital of one tranche, split exactly as NUMERIC_POLICY section 5 requires."""

    tranche_id: str
    symbol: str
    approved_capital: str
    approved_quantity: str
    held: str = "0"
    reserved: str = "0"
    filled: str = "0"
    closing_retained: str = "0"
    slot_committed: bool = True

    def __post_init__(self) -> None:
        if not self.tranche_id or not self.symbol:
            raise PortfolioCommitmentError("tranche_id and symbol are required")
        if parse_decimal_text(self.approved_capital) <= 0 or parse_decimal_text(self.approved_quantity) <= 0:
            raise PortfolioCommitmentError("approved capital and quantity must be positive")
        if self.total > parse_decimal_text(self.approved_capital):
            raise PortfolioCommitmentError("commitment cannot exceed approved capital")
        if not self.slot_committed and self.total != 0:
            raise PortfolioCommitmentError("a released tranche cannot keep capital")

    @property
    def total(self) -> Fraction:
        return sum(
            (parse_decimal_text(value) for value in (self.held, self.reserved, self.filled, self.closing_retained)),
            Fraction(0),
        )

    def to_payload(self) -> dict[str, Any]:
        return {
            "tranche_id": self.tranche_id,
            "symbol": self.symbol,
            "approved_capital": self.approved_capital,
            "approved_quantity": self.approved_quantity,
            "held": self.held,
            "reserved": self.reserved,
            "filled": self.filled,
            "closing_retained": self.closing_retained,
            "slot_committed": self.slot_committed,
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> "TrancheCommitment":
        return cls(**{field: payload[field] for field in cls.__dataclass_fields__})


def hold_commitment(*, tranche_id: str, symbol: str, approved_capital: str, approved_quantity: str) -> TrancheCommitment:
    return TrancheCommitment(
        tranche_id=tranche_id,
        symbol=symbol.upper(),
        approved_capital=approved_capital,
        approved_quantity=approved_quantity,
        held=approved_capital,
    )


def entry_commitment(current: TrancheCommitment, *, filled_quantity: str, remaining_quantity: str) -> TrancheCommitment:
    """Apply entry facts of a tranche that has no active close."""

    _require_live(current)
    if parse_decimal_text(current.closing_retained) != 0:
        raise PortfolioCommitmentError("a closing tranche keeps its whole commitment")
    approved = parse_decimal_text(current.approved_capital)
    quantity = parse_decimal_text(current.approved_quantity)
    filled = parse_decimal_text(filled_quantity)
    remaining = parse_decimal_text(remaining_quantity)
    if filled < 0 or remaining < 0 or filled + remaining > quantity:
        raise PortfolioCommitmentError("filled and remaining quantity exceed the approved quantity")
    retained = qcapital_ceil(approved * (filled + remaining) / quantity).value
    filled_capital = qcapital_floor(approved * filled / quantity).value if remaining > 0 else retained
    return replace(
        current,
        held="0",
        filled=canonical_decimal_text(filled_capital),
        reserved=canonical_decimal_text(retained - filled_capital),
    )


def closing_commitment(current: TrancheCommitment, *, quantity_basis: str) -> TrancheCommitment:
    """Freeze the capital of the event's quantity basis until the canonical CLOSED.

    The basis comes from Lifecycle, so a skipped older event cannot change the amount.
    """

    _require_live(current)
    basis = parse_decimal_text(quantity_basis)
    quantity = parse_decimal_text(current.approved_quantity)
    if basis <= 0 or basis > quantity:
        raise PortfolioCommitmentError("closing quantity basis must be within the approved quantity")
    retained = canonical_decimal_text(qcapital_ceil(parse_decimal_text(current.approved_capital) * basis / quantity).value)
    if parse_decimal_text(current.closing_retained) != 0 and current.closing_retained != retained:
        raise PortfolioCommitmentError("closing commitment is frozen")
    return replace(current, held="0", reserved="0", filled="0", closing_retained=retained)


def released_commitment(current: TrancheCommitment) -> TrancheCommitment:
    return replace(current, held="0", reserved="0", filled="0", closing_retained="0", slot_committed=False)


def apply_commitment(
    state: PortfolioState,
    *,
    before: TrancheCommitment | None,
    after: TrancheCommitment,
    as_of: str,
    evidence_id: str,
    reason_code: str,
) -> PortfolioState:
    """Replace one tranche's contribution in the global and coin buckets."""

    if before is not None and (before.tranche_id != after.tranche_id or before.symbol != after.symbol):
        raise PortfolioCommitmentError("commitment identity cannot change")
    coin = next((item for item in state.coins if item.symbol == after.symbol), None)
    if coin is None:
        raise PortfolioCommitmentError(f"portfolio has no state for {after.symbol}")
    updated_coin = replace(coin, buckets=_shift(coin.buckets, before, after))
    return replace(
        state,
        revision=state.revision + 1,
        as_of=as_of,
        evidence_id=evidence_id,
        reason_code=reason_code,
        global_buckets=_shift(state.global_buckets, before, after),
        coins=tuple(updated_coin if item.symbol == after.symbol else item for item in state.coins),
    )


def mark_coin_unconfirmed(
    state: PortfolioState, *, before: TrancheCommitment, after: TrancheCommitment
) -> PortfolioState:
    """Stop the coin of one Order Event and keep what the event released out of reach of other coins."""

    released = max(before.total - after.total, Fraction(0))
    coins = []
    for coin in state.coins:
        if coin.symbol == after.symbol:
            coin = replace(
                coin,
                health=PortfolioHealth.RECONCILING,
                unconfirmed_released_capital=canonical_decimal_text(
                    parse_decimal_text(coin.unconfirmed_released_capital) + released
                ),
                unconfirmed_released_tranches=coin.unconfirmed_released_tranches
                + max(int(before.slot_committed) - int(after.slot_committed), 0),
            )
        coins.append(coin)
    return replace(state, coins=tuple(coins))


def mark_coin_problem(
    state: PortfolioState, *, symbol: str, reason_code: str, allocation_capital: str, allocation_tranches: int
) -> PortfolioState:
    """Stop one coin for a problem of its own (methodology v1.2.20 sections 1.2 and 2.1).

    Until it is confirmed the coin counts against the global limits with at least its whole
    allocation, so exposure that is still uncertain never lets other coins pass the shared limits.
    Released capacity it already carries stays counted.
    """

    coins = []
    for coin in state.coins:
        if coin.symbol == symbol.upper():
            coin = replace(
                coin,
                health=PortfolioHealth.RECONCILING,
                problem_reason=coin.problem_reason or reason_code,
                problem_capital=canonical_decimal_text(
                    max(parse_decimal_text(coin.problem_capital), parse_decimal_text(allocation_capital))
                ),
                problem_tranches=max(coin.problem_tranches, allocation_tranches),
            )
        coins.append(coin)
    return replace(state, coins=tuple(coins))


def _shift(buckets: CommitmentBuckets, before: TrancheCommitment | None, after: TrancheCommitment) -> CommitmentBuckets:
    def moved(current: str, name: str) -> str:
        previous = Fraction(0) if before is None else parse_decimal_text(getattr(before, name))
        value = parse_decimal_text(current) - previous + parse_decimal_text(getattr(after, name))
        if value < 0:
            raise PortfolioCommitmentError(f"{name} bucket would become negative")
        return canonical_decimal_text(value)

    slots = buckets.committed_tranches - int(before is not None and before.slot_committed) + int(after.slot_committed)
    if slots < 0:
        raise PortfolioCommitmentError("committed tranche count would become negative")
    return CommitmentBuckets(
        held_committed_capital=moved(buckets.held_committed_capital, "held"),
        reserved_committed_capital=moved(buckets.reserved_committed_capital, "reserved"),
        filled_committed_capital=moved(buckets.filled_committed_capital, "filled"),
        closing_retained_committed_capital=moved(buckets.closing_retained_committed_capital, "closing_retained"),
        committed_tranches=slots,
    )


def _require_live(commitment: TrancheCommitment) -> None:
    if not commitment.slot_committed:
        raise PortfolioCommitmentError("commitment is already released")


__all__ = [
    "PortfolioCommitmentError",
    "TrancheCommitment",
    "apply_commitment",
    "closing_commitment",
    "entry_commitment",
    "hold_commitment",
    "mark_coin_unconfirmed",
    "released_commitment",
]
