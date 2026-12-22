"""Portfolio side of the canonical chain: gates, commitments, confirmation and Coins."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from triggertrade.canonical_json import canonical_json_digest
from triggertrade.coins_scope import CoinScopeDelta, CoinsAction
from triggertrade.execution.canonical_port import AccountSnapshot, ExecutionRole
from triggertrade.persistence import PortfolioFinalReceiptStore
from triggertrade.persistence.coins_scope_store import CoinsScopeStore
from triggertrade.persistence.durable_messages import DurableMessageStore
from triggertrade.persistence.lifecycle_tranche_store import LifecycleTrancheStore
from triggertrade.persistence.order_spec_store import OrderSpecStore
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
    mark_coin_problem,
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
_UNEXPLAINED = "UNEXPLAINED_ACCOUNT_EXPOSURE"


@dataclass(frozen=True)
class AccountComparison:
    """Result of one comparison of account facts with Portfolio's state."""

    # Coins that differ from what Portfolio applied, with what it expected; remembered for the next call.
    differences: dict[str, Any] = field(default_factory=dict)
    # Orders or positions that no Order Event explains: (symbol, side, position, open entry).
    unexplained: tuple[tuple[str, str, str, str], ...] = ()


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

    def stop_coin(self, *, symbol: str, at: str, reason_code: str) -> bool:
        """Stop one coin for a problem of its own; False when the portfolio has no such coin."""

        state = self.state()
        if symbol.upper() not in {coin.symbol for coin in state.coins}:
            return False
        updated = self._with_problem(state, symbol=symbol, reason_code=reason_code, at=at)
        if updated.coins == state.coins:
            return True
        self._states.record(
            state=replace(
                updated,
                revision=state.revision + 1,
                as_of=at,
                reason_code=reason_code,
                evidence_id=f"coin-stop:{state.revision}:{symbol.upper()}:{reason_code}",
            ),
            evidence_kind=reason_code,
        )
        return True

    def _with_problem(self, state: PortfolioState, *, symbol: str, reason_code: str, at: str) -> PortfolioState:
        allocation = self._allocation(symbol=symbol, at=at)
        return mark_coin_problem(
            state,
            symbol=symbol,
            reason_code=reason_code,
            allocation_capital=_decimal_text(allocation),
            allocation_tranches=self._coin_slots(),
        )

    def _allocation(self, *, symbol: str, at: str) -> Decimal:
        """The coin's whole allocation of the day; zero while the day has no base, when nothing is granted."""

        window = accounting_day_window(at)
        record = self._days.get_day(portfolio_id=self._portfolio_id, accounting_day_id=window.accounting_day_id)
        coin = next((item for item in self._rules.draft.coins if item.symbol.upper() == symbol.upper()), None)
        if record is None or record.day.daily_portfolio_base is None or coin is None or coin.max_allocation_pct is None:
            return _ZERO
        return Decimal(record.day.daily_portfolio_base) * coin.max_allocation_pct

    def unproven_day_boundary(self, *, at: str) -> datetime | None:
        """The boundary instant whose wallet capital the day still needs, or None when proven.

        The account is read outside the transaction with this instant, then passed to `ensure_day`.
        """

        window = accounting_day_window(at)
        record = self._days.get_day(portfolio_id=self._portfolio_id, accounting_day_id=window.accounting_day_id)
        if record is not None and record.day.rollover_state is RolloverState.PROVEN:
            return None
        return _instant(window.boundary_start_at)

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
        self._refresh_problem_reserves(at=at)

    def _refresh_problem_reserves(self, *, at: str) -> None:
        """A coin stopped before the day had its base keeps a reserve of zero: give it the whole
        allocation of the day now, so other coins never use its share (v1.2.20 section 2.1)."""

        state = self.state()
        updated = state
        for coin in state.coins:
            if coin.problem_reason is not None:
                updated = self._with_problem(updated, symbol=coin.symbol, reason_code=coin.problem_reason, at=at)
        if updated.coins == state.coins:
            return
        self._states.record(
            state=replace(
                updated,
                revision=state.revision + 1,
                as_of=at,
                reason_code="PROBLEM_RESERVE_REFRESHED",
                evidence_id=f"coin-reserve:{state.revision}",
            ),
            evidence_kind="PROBLEM_RESERVE_REFRESHED",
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
        uncertain_symbols: frozenset[str] | set[str],
        bot_sides: frozenset[tuple[str, str]] | set[tuple[str, str]] = frozenset(),
        read_revision: int,
        seen: Mapping[str, Any],
    ) -> "AccountComparison":
        """Compare account facts with everything Portfolio has applied (methodology v1.2.20 section 1).

        `read_revision` is the state revision from before the snapshot. `seen` holds the differences of
        the previous call. A coin with a submission or tranche that is not resolved is neither compared
        nor confirmed; only that coin waits. `bot_sides` are the (symbol, side) pairs of the bot's own
        live orders and sent create calls: exposure on any other side is unexplained, even on a coin
        that waits. A first difference on the side of a live order of the bot
        stops its coin, because an order may fill between two readings. An order or position that no
        Order Event explains stops the account until none remains.
        """

        state = self.state()
        if snapshot is None or not snapshot.complete:
            self.distrust(at=at, reason_code="ACCOUNT_FACTS_UNAVAILABLE")
            return AccountComparison()
        if state.revision != read_revision:
            return AccountComparison(differences=dict(seen))
        expected: dict[tuple[str, str], tuple[Decimal, Decimal]] = {}
        # Coins whose newest event is later than the snapshot, and coins that are not resolved.
        outdated: set[str] = set()
        # The same, by side: only these sides of those coins are excused from "unexplained".
        outdated_sides: set[tuple[str, str]] = set()
        unresolved: set[str] = {symbol.upper() for symbol in uncertain_symbols}
        tranches = self._tranches()
        for tranche in tranches:
            symbol = tranche.commitment.symbol
            if tranche.lifecycle_state in _UNCONFIRMED_STATES:
                unresolved.add(symbol)
            if not tranche.last_revision:
                continue
            if _instant(tranche.last_event_at) > snapshot.observed_at:
                outdated.add(symbol)
                outdated_sides.add((symbol, tranche.direction))
            key = (symbol, tranche.direction)
            position, entry = expected.get(key, (_ZERO, _ZERO))
            expected[key] = (position + Decimal(tranche.exposure), entry + Decimal(tranche.remaining))
        # A tranche that ended after the snapshot also makes it outdated: the account may not show the end yet.
        waiting_coins = {coin.symbol for coin in state.coins if coin.health is not PortfolioHealth.LIVE}
        for side, newest in self._newest_events(waiting_coins).items():
            if newest > snapshot.observed_at:
                outdated.add(side[0])
                outdated_sides.add(side)
        actual = {
            (item.symbol.upper(), item.direction): (item.position_quantity, item.open_entry_quantity)
            for item in snapshot.exposures
        }
        zero = (_ZERO, _ZERO)
        portfolio = {coin.symbol for coin in state.coins}
        different = {key for key in {*expected, *actual} if expected.get(key, zero) != actual.get(key, zero)}
        # Nothing of this bot is known on that side, or the symbol is not in the portfolio at all.
        # Only a side is excused, never a whole coin: a coin that waits may still show a foreign side.
        bot = {(symbol.upper(), side) for symbol, side in bot_sides}
        bot |= {(tranche.commitment.symbol, tranche.direction) for tranche in tranches if tranche.last_revision}
        unexplained = {
            key
            for key in different
            if key[0] not in portfolio or (key not in expected and key not in bot | outdated_sides)
        }
        compared = {key for key in different - unexplained if key[0] not in unresolved | outdated}
        differences = {
            symbol: sorted((key[1], *map(str, value)) for key, value in expected.items() if key[0] == symbol)
            for symbol in {key[0] for key in compared}
        }
        repeated = {symbol for symbol, value in differences.items() if seen.get(symbol) == value}
        unexplained |= {key for key in compared if key[0] in repeated}
        if unexplained:
            if state.health is PortfolioHealth.LIVE or state.reason_code != _UNEXPLAINED:
                self._stop_account(state, at=_text_time(snapshot.observed_at), reason_code=_UNEXPLAINED)
            return AccountComparison(
                unexplained=tuple(
                    sorted(
                        (key[0], key[1], str(actual.get(key, zero)[0]), str(actual.get(key, zero)[1]))
                        for key in unexplained
                    )
                )
            )
        waiting = {coin.symbol for coin in state.coins if coin.health is not PortfolioHealth.LIVE}
        if state.health is not PortfolioHealth.LIVE:
            waiting = set(portfolio)
        confirmed = waiting - outdated - unresolved - set(differences)
        stopped = set(differences)
        if state.health is not PortfolioHealth.LIVE or confirmed or stopped:
            self._record_confirmation(state, snapshot, confirmed=confirmed, stopped=stopped, at=at)
        return AccountComparison(differences=differences)

    def _stop_account(self, state: PortfolioState, *, at: str, reason_code: str) -> None:
        stale = mark_stale(
            state=state, as_of=at, evidence_id=f"stale:{state.revision}:{reason_code}", reason_code=reason_code
        )
        self._states.record(state=stale, evidence_kind=reason_code)

    def _record_confirmation(
        self,
        state: PortfolioState,
        snapshot: AccountSnapshot,
        *,
        confirmed: set[str],
        stopped: set[str] | frozenset[str] = frozenset(),
        at: str,
    ) -> None:
        """The account is known again; each coin is confirmed or stopped on its own."""

        live = mark_live(
            state=state,
            as_of=_text_time(snapshot.observed_at),
            evidence_id=f"confirmed:{state.revision}:{snapshot.evidence_id}",
        )
        coins = []
        for coin in live.coins:
            if coin.symbol in confirmed:
                coin = _confirmed(coin)
            elif coin.health is PortfolioHealth.LIVE and state.health is not PortfolioHealth.LIVE:
                # Not confirmed by this first reading after an account stop.
                coin = replace(coin, health=PortfolioHealth.RECONCILING)
            coins.append(coin)
        live = replace(live, coins=tuple(coins))
        for symbol in stopped:
            live = self._with_problem(live, symbol=symbol, reason_code="ACCOUNT_DIFFERENCE", at=at)
        self._states.record(state=live, evidence_kind="ACCOUNT_SNAPSHOT")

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

    def entry_loss_gate(self, *, at: str) -> DailyLossGateResult | None:
        """The daily loss gate for new exposure (methodology v1.2.20 sections 2.2 and 2.3).

        Besides the posted results it assumes that every open tranche of a coin stopped by a problem
        closes at its stop loss, and it refuses while an Order Event with a realized result waits.
        This only refuses new exposure: it never posts a result and never sets the latch.
        """

        posted = self.daily_loss(at=at)
        if posted is None or posted.blocked:
            return posted
        # Section 2.3 holds whether or not the daily limit is enabled.
        events = DurableMessageStore(self._connection).undelivered_order_events(consumer=_OWNER)
        if any(realized for _, realized in events):
            return replace(posted, status=PortfolioGateStatus.UNAVAILABLE, blocked=True, reason_code="ORDER_EVENTS_NOT_APPLIED", latched=False)
        if not self._rules.draft.daily_loss_limit_enabled:
            return posted
        assumed = self._assumed_loss()
        if assumed is None:
            return replace(posted, status=PortfolioGateStatus.UNAVAILABLE, blocked=True, reason_code="WORST_CASE_UNAVAILABLE", latched=False)
        if assumed == _ZERO:
            return posted
        window = accounting_day_window(at)
        day = self._days.get_day(portfolio_id=self._portfolio_id, accounting_day_id=window.accounting_day_id).day
        realized = Decimal(day.daily_realized_pnl) - assumed
        worst = evaluate_daily_loss_gate(
            replace(day, daily_realized_pnl=_decimal_text(realized)),
            enabled=True,
            daily_loss_limit_pct=self._loss_limit_pct(),
            evaluated_at=at,
        )
        if not worst.blocked:
            return posted
        return replace(worst, reason_code="DAILY_LOSS_WORST_CASE", latched=False)

    def _assumed_loss(self) -> Decimal | None:
        """Loss to the stop loss of every open tranche of a coin stopped by a problem, with taker fees.

        The whole approved quantity counts, because a live remainder may still fill. A filled part
        uses its actual entry price. None when an order specification is missing.
        """

        problem = set(self.state().problem_coins)
        if not problem:
            return _ZERO
        fee_rate = Decimal(str(self._rules.draft.taker_fee_rate))
        specs = OrderSpecStore(self._connection)
        total = _ZERO
        for ledger in LifecycleTrancheStore(self._connection).list_open():
            if ledger.identity["symbol"].upper() not in problem:
                continue
            record = specs.get_by_order_spec_id(order_spec_id=ledger.identity["order_spec_id"])
            if record is None:
                return None
            spec = record.payload["order_spec"]
            price, stop = Decimal(spec["entry"]["price"]), Decimal(spec["stop_loss"]["price"])
            entries = [item for item in ledger.executions if item.role is ExecutionRole.ENTRY]
            filled = sum((item.quantity for item in entries), _ZERO)
            unfilled = max(ledger.quantity - filled, _ZERO)
            loss = sum((item.quantity * abs(item.price - stop) + item.fee for item in entries), _ZERO)
            loss += unfilled * abs(price - stop) + unfilled * price * fee_rate
            loss += ledger.quantity * stop * fee_rate
            total += loss
        return total

    def grant_policy(self, *, symbol: str, at: str) -> PortfolioGrantPolicy | None:
        caps = self._caps(symbol=symbol, at=at)
        loss = self.entry_loss_gate(at=at)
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
        loss = self.entry_loss_gate(at=at)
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
        # An event for released capital, or a tranche that needs reconciliation, is a problem of
        # this coin only (v1.2.20 section 1.2).
        if released:
            state = self._with_problem(state, symbol=body["symbol"], reason_code="EVENT_AFTER_RELEASE", at=body["occurred_at"])
        elif body["lifecycle_state"] in _UNCONFIRMED_STATES:
            state = self._with_problem(state, symbol=body["symbol"], reason_code=body["lifecycle_state"], at=body["occurred_at"])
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

    def _newest_events(self, symbols: set[str]) -> dict[tuple[str, str], datetime]:
        """Time of the newest event applied to any tranche of these coins by side, ended ones included."""

        if not symbols:
            return {}
        with self._connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT payload_json #>> '{portfolio_tranche,commitment,symbol}',
                       payload_json #>> '{portfolio_tranche,direction}',
                       payload_json #>> '{portfolio_tranche,last_event_at}'
                FROM triggertrade_owner_state_records
                WHERE owner = %s AND state_type = %s
                  AND upper(payload_json #>> '{portfolio_tranche,commitment,symbol}') = ANY(%s)
                  AND COALESCE((payload_json #>> '{portfolio_tranche,last_revision}')::int, 0) > 0
                """,
                (_OWNER, _TRANCHE, sorted(symbols)),
            )
            rows = cursor.fetchall()
        newest: dict[tuple[str, str], datetime] = {}
        for symbol, side, at in rows:
            if at is None or side is None:
                continue
            key, instant = (str(symbol).upper(), str(side)), _instant(str(at))
            if key not in newest or instant > newest[key]:
                newest[key] = instant
        return newest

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
        # An unapplied result may reach the loss limit for every coin; any other event concerns its coin.
        events = DurableMessageStore(self._connection).undelivered_order_events(consumer=_OWNER)
        realized_waits = any(realized for _, realized in events)
        waiting_coins = {symbol for symbol, _ in events}
        published = []
        # A coin that is no longer enabled stays in the state and still needs its CLOSE.
        for symbol in dict.fromkeys((*self.symbols(), *(coin.symbol for coin in state.coins))):
            latest = self._coins.get_latest_portfolio_revision(symbol=symbol, for_update=True)
            is_open = latest is not None and latest.action is CoinsAction.OPEN
            wanted = CoinsAction.OPEN if self._may_open(state, symbol=symbol, at=at) else CoinsAction.CLOSE
            if wanted is CoinsAction.CLOSE and not is_open:
                continue
            if wanted is CoinsAction.OPEN and (realized_waits or symbol in waiting_coins):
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
        problem_reason=None,
        problem_capital="0",
        problem_tranches=0,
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
