"""Portfolio side of the canonical chain: gates, commitments, confirmation and Coins."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from triggertrade.canonical_json import canonical_json_digest
from triggertrade.coins_scope import CoinScopeDelta, CoinsAction
from triggertrade.execution.canonical_port import AccountSnapshot
from triggertrade.persistence import PortfolioFinalReceiptStore
from triggertrade.persistence.coins_scope_store import CoinsScopeStore
from triggertrade.persistence.durable_messages import DurableMessageStore
from triggertrade.persistence.portfolio_accounting_day_store import PortfolioAccountingDayStore
from triggertrade.persistence.portfolio_cooldown_store import PortfolioCooldownStore
from triggertrade.persistence.portfolio_state_store import PortfolioStateStore
from triggertrade.persistence.postgres import OwnerStateStore, PostgresPersistenceError
from triggertrade.portfolio_accounting_day import (
    DailyLossGateResult,
    PortfolioGateStatus,
    RolloverState,
    accounting_day_window,
    establish_day_from_boundary_snapshot,
    establish_day_from_reconstruction,
    evaluate_daily_loss_gate,
)
from triggertrade.portfolio_commitments import (
    TrancheCommitment,
    apply_commitment,
    closing_commitment,
    entry_commitment,
    hold_commitment,
    mark_coin_unconfirmed,
    released_commitment,
)
from triggertrade.portfolio_current_booking import PortfolioCurrentBookingPolicy
from triggertrade.portfolio_grants import PortfolioGrantPolicy
from triggertrade.portfolio_state import CoinPortfolioState, PortfolioHealth, PortfolioState, mark_live, mark_stale
from triggertrade.rules.trading import TradingRulesVersion


_OWNER = "Portfolio"
_TRANCHE = "PORTFOLIO_TRANCHE"
_CYCLE = "PORTFOLIO_OPEN_CYCLE"
# The exchange side of such a tranche is unknown, so the whole account is.
_UNCONFIRMED_STATES = frozenset({"SUBMISSION_UNCERTAIN", "RECONCILING", "MANUAL_INTERVENTION_REQUIRED"})
_ZERO = Decimal("0")


class CanonicalPortfolioError(PostgresPersistenceError):
    """Raised when Portfolio facts contradict each other."""


@dataclass(frozen=True)
class _Tranche:
    commitment: TrancheCommitment
    direction: str
    last_revision: int
    last_digest: str | None
    last_event_at: str
    lifecycle_state: str
    exposure: str
    remaining: str

    def to_payload(self) -> dict[str, Any]:
        return {
            "portfolio_tranche": {
                "state_version": 1,
                "commitment": self.commitment.to_payload(),
                "direction": self.direction,
                "last_revision": self.last_revision,
                "last_digest": self.last_digest,
                "last_event_at": self.last_event_at,
                "lifecycle_state": self.lifecycle_state,
                "exposure": self.exposure,
                "remaining": self.remaining,
            }
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> "_Tranche":
        body = payload["portfolio_tranche"]
        return cls(
            commitment=TrancheCommitment.from_payload(body["commitment"]),
            **{name: body[name] for name in cls.__dataclass_fields__ if name != "commitment"},
        )


class CanonicalPortfolio:
    """Portfolio decisions of one transaction. The caller owns the connection."""

    def __init__(
        self,
        connection,
        *,
        portfolio_id: str,
        rules: TradingRulesVersion,
        enabled_coins: Callable[[], frozenset[str] | None],
    ) -> None:
        self._connection = connection
        self._owner = OwnerStateStore(connection)
        self._states = PortfolioStateStore(connection)
        self._days = PortfolioAccountingDayStore(connection)
        self._cooldowns = PortfolioCooldownStore(connection)
        self._coins = CoinsScopeStore(connection)
        self._portfolio_id = portfolio_id
        self._rules = rules
        self._enabled_coins = enabled_coins

    # State ----------------------------------------------------------------

    def symbols(self) -> tuple[str, ...]:
        return tuple(
            coin.symbol.upper()
            for coin in self._rules.draft.coins
            if coin.enabled and coin.max_allocation_pct is not None
        )

    def bootstrap(self, *, at: str) -> PortfolioState:
        """Seed configured coins once; the state stays STALE until facts confirm it."""

        current = self._states.get_current(portfolio_id=self._portfolio_id, for_update=True)
        if current is not None:
            known = {coin.symbol for coin in current.state.coins}
            added = tuple(CoinPortfolioState(symbol=symbol) for symbol in self.symbols() if symbol not in known)
            if not added:
                return current.state
            evidence = f"coins-added:{current.state.revision}"
            stale = mark_stale(state=current.state, as_of=at, evidence_id=evidence, reason_code="COINS_ADDED")
            extended = replace(stale, coins=(*stale.coins, *added))
            return self._states.record(state=extended, evidence_kind="COINS_ADDED")[0].state
        state = PortfolioState(
            portfolio_id=self._portfolio_id,
            revision=1,
            health=PortfolioHealth.STALE,
            as_of=at,
            coins=tuple(CoinPortfolioState(symbol=symbol) for symbol in self.symbols()),
            reason_code="BOOTSTRAP",
            evidence_id=f"bootstrap:{self._portfolio_id}",
        )
        return self._states.record(state=state, evidence_kind="BOOTSTRAP")[0].state

    def state(self) -> PortfolioState:
        record = self._states.get_current(portfolio_id=self._portfolio_id, for_update=True)
        if record is None:
            raise CanonicalPortfolioError("portfolio state was not bootstrapped")
        return record.state

    def distrust(self, *, at: str, reason_code: str) -> None:
        """Facts may have changed unseen: keep the buckets, stop new entries until confirmed."""

        state = self.state()
        if state.health is PortfolioHealth.STALE:
            return
        stale = mark_stale(
            state=state, as_of=at, evidence_id=f"stale:{state.revision}:{reason_code}", reason_code=reason_code
        )
        self._states.record(state=stale, evidence_kind=reason_code)

    def ensure_day(self, *, at: str, wallet_capital_at: Callable[[datetime], Decimal | None]) -> None:
        """Create the accounting day, or give an unproven day its boundary value."""

        window = accounting_day_window(at)
        record = self._days.get_day(portfolio_id=self._portfolio_id, accounting_day_id=window.accounting_day_id)
        if record is not None and record.day.rollover_state is RolloverState.PROVEN:
            return
        capital = wallet_capital_at(_instant(window.boundary_start_at))
        evidence_id = f"day:{self._portfolio_id}:{window.accounting_day_id}"
        if capital is None:
            if record is None:
                self._create_unproven_day(window.boundary_start_at)
            return
        proven = establish_day_from_boundary_snapshot(
            portfolio_id=self._portfolio_id,
            boundary_instant=window.boundary_start_at,
            strategy_wallet_capital_excluding_unrealized_pnl=_decimal_text(capital),
            evidence_id=evidence_id,
        )
        draft = self._rules.draft
        self._days.prove_base_once(
            proven,
            daily_loss_enabled=bool(draft.daily_loss_limit_enabled),
            daily_loss_limit_pct=self._loss_limit_pct(),
            proven_at=at,
        )

    def _create_unproven_day(self, boundary: str) -> None:
        self._days.record_day(
            establish_day_from_reconstruction(
                portfolio_id=self._portfolio_id,
                boundary_instant=boundary,
                reconstructed_wallet_capital=None,
                evidence_id=f"unproven:{self._portfolio_id}:{boundary}",
                complete_authoritative_cashflow_history=False,
            )
        )

    def _loss_limit_pct(self) -> str | None:
        # Trading rules store a fraction, the gate expects a percentage.
        limit = self._rules.draft.daily_loss_limit_pct
        return None if limit is None else _decimal_text(limit * 100)

    def coin_enabled(self, symbol: str) -> bool | None:
        """Read the owner's current choice; None when it cannot be read."""

        enabled = self._enabled_coins()
        if enabled is None:
            return None
        return symbol.upper() in self.symbols() and symbol.upper() in enabled

    def confirm(
        self,
        snapshot: AccountSnapshot | None,
        *,
        at: str,
        uncertain_submissions: bool,
        read_revision: int,
        seen: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Compare account facts with everything Portfolio has applied.

        `read_revision` is the state revision from before the snapshot. `seen` is the result of the
        previous call: the coins that differed and what Portfolio expected of them. An order may fill
        between supervision and the snapshot, so a first difference stops only its coin. If the next
        supervision does not explain it, the account itself is unknown.
        """

        state = self.state()
        if snapshot is None or not snapshot.complete:
            self.distrust(at=at, reason_code="ACCOUNT_FACTS_UNAVAILABLE")
            return {}
        if uncertain_submissions or state.revision != read_revision:
            return dict(seen)
        expected: dict[tuple[str, str], tuple[Decimal, Decimal]] = {}
        # Coins whose newest event is later than the snapshot.
        outdated: set[str] = set()
        for tranche in self._tranches():
            if tranche.lifecycle_state in _UNCONFIRMED_STATES:
                return {}
            if not tranche.last_revision:
                continue
            if _instant(tranche.last_event_at) > snapshot.observed_at:
                outdated.add(tranche.commitment.symbol)
            key = (tranche.commitment.symbol, tranche.direction)
            position, entry = expected.get(key, (_ZERO, _ZERO))
            expected[key] = (position + Decimal(tranche.exposure), entry + Decimal(tranche.remaining))
        actual = {
            (item.symbol.upper(), item.direction): (item.position_quantity, item.open_entry_quantity)
            for item in snapshot.exposures
        }
        zero = (_ZERO, _ZERO)
        different = {key for key in {*expected, *actual} if expected.get(key, zero) != actual.get(key, zero)}
        if state.health is not PortfolioHealth.LIVE:
            if not different and not outdated:
                self._record_confirmation(state, snapshot, confirmed={coin.symbol for coin in state.coins})
            return {}
        waiting = {coin.symbol for coin in state.coins if coin.health is not PortfolioHealth.LIVE}
        differences = {
            symbol: sorted((key[1], *map(str, value)) for key, value in expected.items() if key[0] == symbol)
            for symbol in {key[0] for key in different} - outdated
        }
        # Nothing of this bot is known on that side of a coin that had no new event.
        foreign = any(key not in expected and key[0] not in waiting for key in different)
        if foreign or any(seen.get(symbol) == value for symbol, value in differences.items()):
            self.distrust(at=_text_time(snapshot.observed_at), reason_code="UNEXPLAINED_ACCOUNT_EXPOSURE")
            return {}
        confirmed, stopped = waiting - outdated - set(differences), set(differences) - waiting
        if confirmed or stopped:
            self._record_confirmation(state, snapshot, confirmed=confirmed, stopped=stopped)
        return differences

    def _record_confirmation(
        self,
        state: PortfolioState,
        snapshot: AccountSnapshot,
        *,
        confirmed: set[str],
        stopped: set[str] | frozenset[str] = frozenset(),
    ) -> None:
        live = mark_live(
            state=state,
            as_of=_text_time(snapshot.observed_at),
            evidence_id=f"confirmed:{state.revision}:{snapshot.evidence_id}",
        )
        coins = []
        for coin in live.coins:
            if coin.symbol in confirmed:
                coin = _confirmed(coin)
            elif coin.symbol in stopped:
                coin = replace(coin, health=PortfolioHealth.RECONCILING)
            coins.append(coin)
        self._states.record(state=replace(live, coins=tuple(coins)), evidence_kind="ACCOUNT_SNAPSHOT")

    # Policies -------------------------------------------------------------

    def daily_loss(self, *, at: str) -> DailyLossGateResult | None:
        """None means that the accounting day of this instant is not established."""

        window = accounting_day_window(at)
        record = self._days.get_day(portfolio_id=self._portfolio_id, accounting_day_id=window.accounting_day_id)
        if record is None:
            return None
        return evaluate_daily_loss_gate(
            record.day,
            enabled=bool(self._rules.draft.daily_loss_limit_enabled),
            daily_loss_limit_pct=self._loss_limit_pct(),
            evaluated_at=at,
        )

    def grant_policy(self, *, symbol: str, at: str) -> PortfolioGrantPolicy | None:
        caps = self._caps(symbol=symbol, at=at)
        loss = self.daily_loss(at=at)
        if caps is None or loss is None:
            return None
        draft = self._rules.draft
        enabled = bool(draft.daily_loss_limit_enabled)
        return PortfolioGrantPolicy(
            minimum_tranche_capital=_decimal_text(draft.minimum_tranche_capital or _ZERO),
            global_position_cap=_decimal_text(caps[0]),
            coin_allocation_cap=_decimal_text(caps[1]),
            max_open_positions=self._global_slots(),
            max_positions_per_coin=self._coin_slots(),
            daily_loss_blocked=loss.blocked,
            daily_loss_status={"PASS": "PASS", "BLOCKED": "FAIL"}.get(loss.status.value, "UNAVAILABLE"),
            daily_loss_reason_code=loss.reason_code,
            daily_loss_configured_threshold=loss.limit_amount,
            daily_loss_availability="AVAILABLE" if enabled else "NOT_CONFIGURED",
        )

    def booking_policy(self, *, symbol: str, at: str) -> PortfolioCurrentBookingPolicy | None:
        caps = self._caps(symbol=symbol, at=at)
        loss = self.daily_loss(at=at)
        if caps is None or loss is None:
            return None
        cooldown = self._cooldowns.gate_for_symbol(symbol=symbol, as_of=at)
        return PortfolioCurrentBookingPolicy(
            global_position_cap=_decimal_text(caps[0]),
            coin_allocation_cap=_decimal_text(caps[1]),
            max_open_positions=self._global_slots(),
            max_positions_per_coin=self._coin_slots(),
            portfolio_config_id=self._portfolio_id,
            portfolio_config_version=self._rules.rules_version_id,
            portfolio_config_digest=self._rules.config_hash,
            pinned_cooldown_duration_seconds=int((self._rules.draft.cooldown_minutes or 0) * 60),
            daily_loss_blocked=loss.blocked,
            cooldown_status=cooldown.status,
        )

    def _caps(self, *, symbol: str, at: str) -> tuple[Decimal, Decimal] | None:
        """Limits use the day's fixed base, not the current balance (PORTFOLIO_RULES section 4.3)."""

        window = accounting_day_window(at)
        record = self._days.get_day(portfolio_id=self._portfolio_id, accounting_day_id=window.accounting_day_id)
        coin = next((item for item in self._rules.draft.coins if item.symbol.upper() == symbol.upper()), None)
        if record is None or record.day.daily_portfolio_base is None or self.coin_enabled(symbol) is not True:
            return None
        if coin is None or not coin.enabled or coin.max_allocation_pct is None:
            return None
        base = Decimal(record.day.daily_portfolio_base)
        return base * self._rules.draft.max_capital_in_positions_pct, base * coin.max_allocation_pct

    def _global_slots(self) -> int:
        return self._rules.draft.max_open_positions or 1

    def _coin_slots(self) -> int:
        return self._rules.draft.max_positions_per_coin or 1

    # Commitments ----------------------------------------------------------

    def hold(self, *, authorization: Mapping[str, Any], order_spec: Mapping[str, Any], at: str) -> None:
        body, spec = authorization["submit_authorized"], order_spec["order_spec"]
        commitment = hold_commitment(
            tranche_id=body["tranche_id"],
            symbol=body["symbol"],
            approved_capital=body["held_committed_capital"],
            approved_quantity=spec["entry"]["quantity"],
        )
        tranche = _Tranche(
            commitment=commitment,
            direction=spec["direction"],
            last_revision=0,
            last_digest=None,
            last_event_at=at,
            lifecycle_state="READY_TO_SUBMIT",
            exposure="0",
            remaining="0",
        )
        _, inserted = self._owner.put_if_absent(
            owner=_OWNER, state_type=_TRANCHE, state_id=commitment.tranche_id, payload=tranche.to_payload()
        )
        if inserted:
            state = apply_commitment(
                self.state(),
                before=None,
                after=commitment,
                as_of=at,
                evidence_id=f"hold:{body['authorization_id']}",
                reason_code="SUBMISSION_HOLD",
            )
            self._states.record(state=state, evidence_kind="SUBMISSION_HOLD")

    def apply_order_event(self, payload: dict[str, Any], *, delivered_at: str) -> bool:
        """Apply cumulative tranche facts. Older revisions change no bucket."""

        body = payload["order_event"]
        state = self.state()
        record = self._owner.get(owner=_OWNER, state_type=_TRANCHE, state_id=body["tranche_id"])
        if record is None:
            raise CanonicalPortfolioError("order event has no matching hold")
        current = _Tranche.from_payload(record.payload)
        digest = canonical_json_digest(payload)
        if body["lifecycle_revision"] == current.last_revision and digest != current.last_digest:
            raise CanonicalPortfolioError("order event revision was delivered with different content")
        self._cooldowns.apply_order_event(payload)
        if body["lifecycle_revision"] <= current.last_revision:
            return False
        # Released capital is never taken again; a later fact only stops the account.
        released = not current.commitment.slot_committed
        after = current.commitment if released else _commitment_after(current.commitment, body)
        updated = replace(
            current,
            commitment=after,
            last_revision=body["lifecycle_revision"],
            last_digest=digest,
            last_event_at=max(body["occurred_at"], current.last_event_at, key=_instant),
            lifecycle_state=body["lifecycle_state"],
            exposure=body["exposure_qty"],
            remaining=body["remaining_entry_qty"],
        )
        self._owner.compare_and_set(
            owner=_OWNER,
            state_type=_TRANCHE,
            state_id=body["tranche_id"],
            expected_revision=record.revision,
            payload=updated.to_payload(),
        )
        state = apply_commitment(
            state,
            before=current.commitment,
            after=after,
            as_of=body["occurred_at"],
            evidence_id=f"commitment:{body['event_id']}",
            reason_code=body["event_type"],
        )
        state = mark_coin_unconfirmed(state, before=current.commitment, after=after)
        unknown = released or body["lifecycle_state"] in _UNCONFIRMED_STATES
        if unknown and state.health is PortfolioHealth.LIVE:
            state = replace(state, health=PortfolioHealth.RECONCILING)
        self._states.record(state=state, evidence_kind="ORDER_EVENT")
        if body["lifecycle_state"] == "CLOSED":
            self._post_final(payload, delivered_at=delivered_at)
        return True

    def _post_final(self, payload: dict[str, Any], *, delivered_at: str) -> None:
        result = payload["order_event"]["financial_result"]
        window = accounting_day_window(result["accounting_effective_at"])
        if self._days.get_day(portfolio_id=self._portfolio_id, accounting_day_id=window.accounting_day_id) is None:
            self._create_unproven_day(window.boundary_start_at)
        self._days.post_final_result_once(
            portfolio_id=self._portfolio_id,
            accounting_day_id=window.accounting_day_id,
            result_id=result["result_id"],
            tranche_id=result["tranche_id"],
            realized_pnl=result["net_realized_result"],
            delivered_at=delivered_at,
        )
        loss = self.daily_loss(at=result["accounting_effective_at"])
        # An unproven day also blocks entries, but it says nothing about the loss.
        if loss is not None and loss.status is PortfolioGateStatus.BLOCKED:
            self._days.latch_daily_loss_once(
                portfolio_id=self._portfolio_id,
                accounting_day_id=window.accounting_day_id,
                latched_at=delivered_at,
            )
        PortfolioFinalReceiptStore(self._connection).accept_order_event(
            order_event_payload=payload, delivered_at=delivered_at
        )

    def _tranches(self) -> tuple[_Tranche, ...]:
        with self._connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT state_id FROM triggertrade_owner_state_records
                WHERE owner = %s AND state_type = %s
                  AND (
                      (payload_json #>> '{portfolio_tranche,commitment,slot_committed}')::boolean
                      OR payload_json #>> '{portfolio_tranche,lifecycle_state}'
                          NOT IN ('SUBMISSION_FAILED', 'CANCELLED_ZERO_FILL', 'CLOSED')
                  )
                ORDER BY state_id
                """,
                (_OWNER, _TRANCHE),
            )
            ids = [str(row[0]) for row in cursor.fetchall()]
        records = (self._owner.get(owner=_OWNER, state_type=_TRANCHE, state_id=item) for item in ids)
        return tuple(_Tranche.from_payload(record.payload) for record in records if record is not None)

    # Coins ----------------------------------------------------------------

    def cycle_started(self, *, symbol: str, scope_revision: int, decision_cycle_id: str) -> None:
        self._set_cycle(symbol=symbol, scope_revision=scope_revision, decision_cycle_id=decision_cycle_id, done=False)

    def cycle_done(self, *, symbol: str, decision_cycle_id: str) -> None:
        """The cycle ended without a hold, or its hold was booked."""

        record = self._owner.get(owner=_OWNER, state_type=_CYCLE, state_id=symbol.upper())
        if record is None:
            return
        body = record.payload["portfolio_open_cycle"]
        if body["decision_cycle_id"] == decision_cycle_id and not body["done"]:
            self._set_cycle(
                symbol=symbol, scope_revision=body["scope_revision"], decision_cycle_id=decision_cycle_id, done=True
            )

    def _set_cycle(self, *, symbol: str, scope_revision: int, decision_cycle_id: str, done: bool) -> None:
        payload = {
            "portfolio_open_cycle": {
                "state_version": 1,
                "scope_revision": scope_revision,
                "decision_cycle_id": decision_cycle_id,
                "done": done,
            }
        }
        key = {"owner": _OWNER, "state_type": _CYCLE, "state_id": symbol.upper()}
        record = self._owner.get(**key)
        if record is None:
            self._owner.put_if_absent(**key, payload=payload)
        elif scope_revision >= record.payload["portfolio_open_cycle"]["scope_revision"]:
            self._owner.compare_and_set(**key, expected_revision=record.revision, payload=payload)

    def publish_coins(self, *, at: str) -> tuple[CoinScopeDelta, ...]:
        """Send OPEN or CLOSE where the status changed or a finished cycle needs a new OPEN."""

        state = self.state()
        # An event that is not applied yet may stop the account or reach the loss limit.
        events_wait = DurableMessageStore(self._connection).has_undelivered(
            consumer="Portfolio", message_type="ORDER_EVENT"
        )
        published = []
        # A coin that is no longer enabled stays in the state and still needs its CLOSE.
        for symbol in dict.fromkeys((*self.symbols(), *(coin.symbol for coin in state.coins))):
            latest = self._coins.get_latest_portfolio_revision(symbol=symbol, for_update=True)
            is_open = latest is not None and latest.action is CoinsAction.OPEN
            wanted = CoinsAction.OPEN if self._may_open(state, symbol=symbol, at=at) else CoinsAction.CLOSE
            if wanted is CoinsAction.CLOSE and not is_open:
                continue
            if wanted is CoinsAction.OPEN and events_wait:
                continue
            if wanted is CoinsAction.OPEN and is_open and not self._cycle_is_done(symbol, latest.scope_revision):
                continue
            delta = CoinScopeDelta(
                symbol=symbol, scope_revision=1 if latest is None else latest.scope_revision + 1, action=wanted
            )
            self._coins.publish(
                event_id=f"coins:{self._portfolio_id}:{symbol}:{delta.scope_revision}", occurred_at=at, symbols=(delta,)
            )
            published.append(delta)
        return tuple(published)

    def _cycle_is_done(self, symbol: str, scope_revision: int) -> bool:
        record = self._owner.get(owner=_OWNER, state_type=_CYCLE, state_id=symbol)
        if record is None:
            return False
        body = record.payload["portfolio_open_cycle"]
        return bool(body["done"]) and body["scope_revision"] == scope_revision

    def _may_open(self, state: PortfolioState, *, symbol: str, at: str) -> bool:
        policy = self.grant_policy(symbol=symbol, at=at)
        coin = next((item for item in state.coins if item.symbol == symbol), None)
        if policy is None or coin is None or policy.daily_loss_blocked:
            return False
        if state.health_of(symbol) is not PortfolioHealth.LIVE:
            return False
        if self._cooldowns.gate_for_symbol(symbol=symbol, as_of=at).status != "PASS":
            return False
        coin_slots = policy.max_positions_per_coin - coin.buckets.committed_tranches
        # Capacity released by another coin counts as used until that coin is confirmed.
        used_slots = state.global_buckets.committed_tranches + state.unconfirmed_released_tranches
        if policy.max_open_positions <= used_slots or coin_slots <= 0:
            return False
        free_coin = Decimal(policy.coin_allocation_cap) - _committed(coin.buckets)
        used_capital = _committed(state.global_buckets) + Decimal(state.unconfirmed_released_capital)
        free_global = Decimal(policy.global_position_cap) - used_capital
        tranche = free_coin / coin_slots
        return free_coin > 0 and tranche >= Decimal(policy.minimum_tranche_capital) and free_global >= tranche


def _confirmed(coin: CoinPortfolioState) -> CoinPortfolioState:
    return replace(
        coin,
        health=PortfolioHealth.LIVE,
        unconfirmed_released_capital="0",
        unconfirmed_released_tranches=0,
    )


def _commitment_after(current: TrancheCommitment, body: Mapping[str, Any]) -> TrancheCommitment:
    state = body["lifecycle_state"]
    if state in {"SUBMISSION_FAILED", "CANCELLED_ZERO_FILL", "CLOSED"}:
        return released_commitment(current)
    if body["close_commitment_quantity_basis"] is not None:
        return closing_commitment(current, quantity_basis=body["close_commitment_quantity_basis"])
    return entry_commitment(
        current,
        filled_quantity=body["cumulative_entry_filled_qty"],
        remaining_quantity=body["remaining_entry_qty"],
    )


def _committed(buckets) -> Decimal:
    return (
        Decimal(buckets.held_committed_capital)
        + Decimal(buckets.reserved_committed_capital)
        + Decimal(buckets.filled_committed_capital)
        + Decimal(buckets.closing_retained_committed_capital)
    )


def _decimal_text(value: Decimal) -> str:
    return format(value.normalize(), "f") if value != 0 else "0"


def _instant(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _text_time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
