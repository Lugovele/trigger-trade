"""Portfolio Rules-owned state model and deterministic health transitions."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any


class PortfolioStateError(ValueError):
    """Raised when Portfolio state cannot be represented deterministically."""


class PortfolioHealth(StrEnum):
    LIVE = "LIVE"
    RECONCILING = "RECONCILING"
    STALE = "STALE"


@dataclass(frozen=True)
class CommitmentBuckets:
    held_committed_capital: str = "0"
    reserved_committed_capital: str = "0"
    filled_committed_capital: str = "0"
    closing_retained_committed_capital: str = "0"
    committed_tranches: int = 0

    def __post_init__(self) -> None:
        for field in (
            "held_committed_capital",
            "reserved_committed_capital",
            "filled_committed_capital",
            "closing_retained_committed_capital",
        ):
            object.__setattr__(self, field, _decimal_text(getattr(self, field), field=field))
        if not isinstance(self.committed_tranches, int) or isinstance(self.committed_tranches, bool) or self.committed_tranches < 0:
            raise PortfolioStateError("committed_tranches must be a nonnegative integer")

    def to_payload(self) -> dict[str, Any]:
        return {
            "held_committed_capital": self.held_committed_capital,
            "reserved_committed_capital": self.reserved_committed_capital,
            "filled_committed_capital": self.filled_committed_capital,
            "closing_retained_committed_capital": self.closing_retained_committed_capital,
            "committed_tranches": self.committed_tranches,
        }

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "CommitmentBuckets":
        committed_tranches = payload["committed_tranches"]
        if not isinstance(committed_tranches, int) or isinstance(committed_tranches, bool):
            raise PortfolioStateError("committed_tranches must be a nonnegative integer")
        return cls(
            held_committed_capital=str(payload["held_committed_capital"]),
            reserved_committed_capital=str(payload["reserved_committed_capital"]),
            filled_committed_capital=str(payload["filled_committed_capital"]),
            closing_retained_committed_capital=str(payload["closing_retained_committed_capital"]),
            committed_tranches=committed_tranches,
        )


@dataclass(frozen=True)
class CoinPortfolioState:
    symbol: str
    buckets: CommitmentBuckets = field(default_factory=CommitmentBuckets)
    cooldown_until: str | None = None
    # Confirmation of this coin alone; the portfolio health stands for the whole account.
    health: PortfolioHealth = PortfolioHealth.LIVE
    # Released by Order Events, but not yet confirmed by account facts: other coins may not use it.
    unconfirmed_released_capital: str = "0"
    unconfirmed_released_tranches: int = 0
    # Set when the coin is stopped by a problem rather than by an ordinary event (v1.2.20 section 1.2).
    # Until it is confirmed it counts against the global limits with at least its whole allocation.
    problem_reason: str | None = None
    problem_capital: str = "0"
    problem_tranches: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.symbol, str) or not self.symbol:
            raise PortfolioStateError("coin symbol is required")
        object.__setattr__(self, "symbol", self.symbol.upper())
        if self.cooldown_until is not None and (not isinstance(self.cooldown_until, str) or not self.cooldown_until):
            raise PortfolioStateError("cooldown_until must be a non-empty timestamp or null")
        object.__setattr__(self, "health", PortfolioHealth(self.health))
        released = _decimal_text(self.unconfirmed_released_capital, field="unconfirmed_released_capital")
        object.__setattr__(self, "unconfirmed_released_capital", released)
        tranches = self.unconfirmed_released_tranches
        if not isinstance(tranches, int) or isinstance(tranches, bool) or tranches < 0:
            raise PortfolioStateError("unconfirmed_released_tranches must be a nonnegative integer")
        if self.health is PortfolioHealth.LIVE and (released != "0" or tranches):
            raise PortfolioStateError("a confirmed coin has no unconfirmed released capacity")
        if self.problem_reason is not None and (not isinstance(self.problem_reason, str) or not self.problem_reason):
            raise PortfolioStateError("problem_reason must be a non-empty string or null")
        problem_capital = _decimal_text(self.problem_capital, field="problem_capital")
        object.__setattr__(self, "problem_capital", problem_capital)
        problem_tranches = self.problem_tranches
        if not isinstance(problem_tranches, int) or isinstance(problem_tranches, bool) or problem_tranches < 0:
            raise PortfolioStateError("problem_tranches must be a nonnegative integer")
        if self.problem_reason is None and (problem_capital != "0" or problem_tranches):
            raise PortfolioStateError("only a coin stopped by a problem reserves its allocation")
        if self.health is PortfolioHealth.LIVE and self.problem_reason is not None:
            raise PortfolioStateError("a confirmed coin has no problem")

    @property
    def uncertain_capital(self) -> Decimal:
        """What this coin adds to the global cap beyond its committed capital until it is confirmed."""

        committed = sum(
            (
                Decimal(self.buckets.held_committed_capital),
                Decimal(self.buckets.reserved_committed_capital),
                Decimal(self.buckets.filled_committed_capital),
                Decimal(self.buckets.closing_retained_committed_capital),
            ),
            Decimal("0"),
        )
        reserve = max(Decimal(self.problem_capital) - committed, Decimal("0"))
        return Decimal(self.unconfirmed_released_capital) + reserve

    @property
    def uncertain_tranches(self) -> int:
        reserve = max(self.problem_tranches - self.buckets.committed_tranches, 0)
        return self.unconfirmed_released_tranches + reserve

    def to_payload(self) -> dict[str, Any]:
        payload = {"symbol": self.symbol, **self.buckets.to_payload(), "cooldown_until": self.cooldown_until}
        if self.health is not PortfolioHealth.LIVE:
            # A confirmed coin keeps the payload and the digest it had before this field existed.
            payload["confirmation"] = {
                "health": self.health.value,
                "unconfirmed_released_capital": self.unconfirmed_released_capital,
                "unconfirmed_released_tranches": self.unconfirmed_released_tranches,
            }
            if self.problem_reason is not None:
                payload["confirmation"].update(
                    problem_reason=self.problem_reason,
                    problem_capital=self.problem_capital,
                    problem_tranches=self.problem_tranches,
                )
        return payload

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "CoinPortfolioState":
        return cls(
            symbol=str(payload["symbol"]),
            buckets=CommitmentBuckets.from_payload(payload),
            cooldown_until=payload.get("cooldown_until"),
            **payload.get("confirmation", {}),
        )


@dataclass(frozen=True)
class PortfolioState:
    portfolio_id: str
    revision: int
    health: PortfolioHealth
    as_of: str
    global_buckets: CommitmentBuckets = field(default_factory=CommitmentBuckets)
    coins: tuple[CoinPortfolioState, ...] = ()
    reason_code: str | None = None
    evidence_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.portfolio_id, str) or not self.portfolio_id:
            raise PortfolioStateError("portfolio_id is required")
        if not isinstance(self.revision, int) or isinstance(self.revision, bool) or self.revision < 1:
            raise PortfolioStateError("revision must be a positive integer")
        if not isinstance(self.as_of, str) or not self.as_of:
            raise PortfolioStateError("as_of is required")
        object.__setattr__(self, "health", PortfolioHealth(self.health))
        symbols = [coin.symbol for coin in self.coins]
        if len(set(symbols)) != len(symbols):
            raise PortfolioStateError("coin symbols must be unique")
        if self.reason_code is not None and (not isinstance(self.reason_code, str) or not self.reason_code):
            raise PortfolioStateError("reason_code must be a non-empty string or null")
        if self.evidence_id is not None and (not isinstance(self.evidence_id, str) or not self.evidence_id):
            raise PortfolioStateError("evidence_id must be a non-empty string or null")

    def health_of(self, symbol: str) -> PortfolioHealth:
        """Health that decides about new exposure of one coin."""

        if self.health is not PortfolioHealth.LIVE:
            return self.health
        coin = next((item for item in self.coins if item.symbol == symbol.upper()), None)
        return PortfolioHealth.STALE if coin is None else coin.health

    @property
    def fully_confirmed(self) -> bool:
        return self.health is PortfolioHealth.LIVE and all(
            coin.health is PortfolioHealth.LIVE for coin in self.coins
        )

    @property
    def unconfirmed_released_capital(self) -> str:
        """Counts against the global cap until the coin is confirmed: released capacity, and the
        allocation that a coin stopped by a problem may still use."""

        total = sum((coin.uncertain_capital for coin in self.coins), Decimal("0"))
        return _decimal_text(str(total), field="unconfirmed_released_capital")

    @property
    def unconfirmed_released_tranches(self) -> int:
        return sum(coin.uncertain_tranches for coin in self.coins)

    @property
    def problem_coins(self) -> tuple[str, ...]:
        return tuple(coin.symbol for coin in self.coins if coin.problem_reason is not None)

    def to_payload(self) -> dict[str, Any]:
        return {
            "portfolio_state": {
                "portfolio_id": self.portfolio_id,
                "revision": self.revision,
                "health": self.health.value,
                "as_of": self.as_of,
                "reason_code": self.reason_code,
                "evidence_id": self.evidence_id,
                "global": self.global_buckets.to_payload(),
                "coins": [coin.to_payload() for coin in self.coins],
            }
        }

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "PortfolioState":
        body = payload["portfolio_state"]
        revision = body["revision"]
        if not isinstance(revision, int) or isinstance(revision, bool):
            raise PortfolioStateError("revision must be a positive integer")
        return cls(
            portfolio_id=str(body["portfolio_id"]),
            revision=revision,
            health=PortfolioHealth(body["health"]),
            as_of=str(body["as_of"]),
            reason_code=body.get("reason_code"),
            evidence_id=body.get("evidence_id"),
            global_buckets=CommitmentBuckets.from_payload(body["global"]),
            coins=tuple(CoinPortfolioState.from_payload(coin) for coin in body["coins"]),
        )


def initial_portfolio_state(*, portfolio_id: str, as_of: str) -> PortfolioState:
    return PortfolioState(portfolio_id=portfolio_id, revision=1, health=PortfolioHealth.STALE, as_of=as_of)


def mark_reconciling(*, state: PortfolioState, as_of: str, evidence_id: str, reason_code: str) -> PortfolioState:
    return _next_state(
        state=state,
        health=PortfolioHealth.RECONCILING,
        as_of=as_of,
        evidence_id=evidence_id,
        reason_code=reason_code,
    )


def mark_live(*, state: PortfolioState, as_of: str, evidence_id: str, reason_code: str = "PORTFOLIO_FACTS_CONFIRMED") -> PortfolioState:
    return _next_state(
        state=state,
        health=PortfolioHealth.LIVE,
        as_of=as_of,
        evidence_id=evidence_id,
        reason_code=reason_code,
    )


def mark_stale(*, state: PortfolioState, as_of: str, evidence_id: str, reason_code: str) -> PortfolioState:
    return _next_state(
        state=state,
        health=PortfolioHealth.STALE,
        as_of=as_of,
        evidence_id=evidence_id,
        reason_code=reason_code,
    )


def _next_state(
    *,
    state: PortfolioState,
    health: PortfolioHealth,
    as_of: str,
    evidence_id: str,
    reason_code: str,
) -> PortfolioState:
    return PortfolioState(
        portfolio_id=state.portfolio_id,
        revision=state.revision + 1,
        health=health,
        as_of=as_of,
        evidence_id=evidence_id,
        reason_code=reason_code,
        global_buckets=state.global_buckets,
        coins=state.coins,
    )


def _decimal_text(value: str, *, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise PortfolioStateError(f"{field} must be an exact decimal string")
    try:
        resolved = Decimal(value)
    except InvalidOperation as exc:
        raise PortfolioStateError(f"{field} must be an exact decimal string") from exc
    if not resolved.is_finite() or resolved < 0:
        raise PortfolioStateError(f"{field} must be a finite nonnegative decimal string")
    return format(resolved.normalize(), "f") if resolved != 0 else "0"
