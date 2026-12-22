"""Host loop of the canonical chain (docs/architecture/CANONICAL_CHAIN_WIRING_PLAN_V1.md, section 6.4)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import logging
import threading
from typing import Any

from psycopg import OperationalError

from triggertrade.api_adapter_gateway.native_profile import NativeProfileConformanceReport
from triggertrade.execution.canonical_port import AccountFactsPort, CanonicalExecutionPort
from triggertrade.lifecycle_tranche_ledger import TrancheLedger
from triggertrade.persistence import RuntimeHeartbeat
from triggertrade.persistence.durable_messages import DurableMessageStore
from triggertrade.persistence.lifecycle_set_sync_store import LifecycleSetSyncRecord, LifecycleSetSyncStore
from triggertrade.persistence.lifecycle_submission_store import LifecycleSubmissionStore
from triggertrade.persistence.lifecycle_tranche_store import LifecycleTrancheStore
from triggertrade.persistence.postgres import PostgresConnectionFactory, PostgresUnitOfWork
from triggertrade.portfolio_state import PortfolioHealth
from triggertrade.services.canonical_chain import CanonicalChain, ChainConfiguration, canonical_chain_factory
from triggertrade.services.canonical_execution import (
    EntryDecision,
    EntryPermission,
    LifecycleExecutionPump,
    PumpReport,
    describe_failure,
    recent_failed_dispatches,
)
from triggertrade.services.canonical_portfolio import CanonicalPortfolio
from triggertrade.services.canonical_situation import Situation, SituationEvaluator
from triggertrade.services.trading_worker import (
    PostgresMessageClient,
    RuntimeHeartbeatStore,
    TargetTradingWorker,
)
from triggertrade.set_engine.cancellation import F013PendingValidity


_LOGGER = logging.getLogger(__name__)
CANONICAL_LOOP_COMPONENT = "canonical_chain_loop"
CUTOFF = timedelta(minutes=5)
_MAX_TRANSIENT_FAILURES = 3
# Missing data of a cutoff is requested again this often and awaited this long (v1.2.20 section 4).
_DATA_REQUESTS = 3
_DATA_WAIT = timedelta(seconds=60)
# An open cutoff of a placed order is given up after this long, without any cancel.
_OPEN_CUTOFF_LIMIT = timedelta(days=1)
# Open cutoffs of one placed order read per cycle; one of them may be requested again.
_OPEN_CUTOFF_READS = 3
# Answer of `_observations` while the data of a cutoff may still arrive.
_LATE = object()
_CHAIN_CONSUMERS = ("Portfolio", "Set", "Position", "Lifecycle", "Order Lifecycle")
# Delivered even when the rest of the chain is stopped: they only end pending entries.
_SAFETY_MESSAGES = (("Set", "ORDER_PLACED"), ("Order Lifecycle", "ORDER_CANCEL_SIGNAL"))


@dataclass
class LoopReport:
    blocked_reason: str | None = None
    supervision: PumpReport = field(default_factory=PumpReport)
    messages: int = 0
    matches: list[str] = field(default_factory=list)
    created: int = 0
    pending_checks: int = 0
    waiting: list[str] = field(default_factory=list)
    portfolio_live: bool = False
    unconfirmed_coins: list[str] = field(default_factory=list)
    attention: list[str] = field(default_factory=list)

    @property
    def idle(self) -> bool:
        return not (self.messages or self.matches or self.created or self.pending_checks)


class CanonicalLoop:
    """One process runs one loop. Entries stop on any doubt; supervision never stops."""

    def __init__(
        self,
        *,
        factory: PostgresConnectionFactory,
        configuration: ChainConfiguration,
        situations: SituationEvaluator,
        symbols: Sequence[str],
        port: CanonicalExecutionPort,
        account: AccountFactsPort,
        heartbeats: RuntimeHeartbeatStore,
        conformance: NativeProfileConformanceReport | None = None,
        worker_id: str | None = None,
        read_attempts: int = 3,
        read_pause: Callable[[], None] = lambda: None,
        entries_enabled: bool = True,
    ) -> None:
        self._factory = factory
        # The owner's choice of coins is read once per cycle, outside every transaction, and the
        # same answer serves every check of that cycle (v1.2.20 section 5).
        self._read_enabled_coins = configuration.enabled_coins
        self._enabled_coins: frozenset[str] | None = None
        configuration = replace(configuration, enabled_coins=lambda: self._enabled_coins)
        self._config = configuration
        self._situations = situations
        self._symbols = tuple(symbols)
        self._account = account
        self._heartbeats = heartbeats
        self._pump = LifecycleExecutionPump(
            factory,
            port,
            clock=configuration.clock,
            conformance=conformance,
            read_attempts=read_attempts,
            read_pause=read_pause,
            entries_enabled=entries_enabled,
        )
        self._read_attempts = max(1, read_attempts)
        self._read_pause = read_pause
        self._client = PostgresMessageClient(factory, canonical_chain=canonical_chain_factory(configuration))
        self._worker = TargetTradingWorker(
            runtime_store=heartbeats,
            message_client_factory=lambda: self._client,
            worker_id=worker_id,
            consumers=_CHAIN_CONSUMERS,
            clock=configuration.clock,
        )
        self._blocked_reason: str | None = None
        self._transient_failures: dict[str, int] = {}
        self._started = False
        self._evaluated: dict[str, datetime] = {}
        # A cutoff whose market facts are missing is tried again until the next cutoff begins.
        self._unresolved: dict[str, Situation] = {}
        self._given_up: dict[str, int] = {}
        self._checked_ahead: dict[str, datetime] = {}
        # Unexplained differences of the previous account comparison. A restart needs none of them.
        self._differences: dict[str, Any] = {}
        # Owner messages already written by this process; the store also deduplicates by key.
        self._notified: set[str] = set()
        # Requests for missing cutoff data, by cycle or tranche and cutoff; a restart may repeat them.
        self._refreshes: dict[tuple[str, datetime], int] = {}
        # Reads of each open cutoff of a placed order, so the bounded reads take turns.
        self._reads: dict[tuple[str, datetime], int] = {}
        # When each counted key was last used; a key unused for a day is forgotten.
        self._used: dict[tuple[str, datetime], datetime] = {}

    @property
    def blocked_reason(self) -> str | None:
        return self._blocked_reason

    def run_forever(self, *, stop: threading.Event, poll_seconds: float = 2.0) -> None:
        while not stop.is_set():
            self.run_once()
            stop.wait(poll_seconds)

    def run_once(self) -> LoopReport:
        report = LoopReport()
        self._enabled_coins = self._read_enabled_coins_safely()
        self._forget_old_requests()
        if not self._started:
            self._started = self._guarded("start", self._start)
        supervised = self._guarded("supervision", lambda: self._supervise(report))
        self._guarded("pending_monitor", lambda: self._monitor_pending_entries(report))
        self._deliver_safety_messages()
        # Without the facts of this cycle nothing may be granted, booked, created or confirmed.
        if self._started and supervised:
            for name, step in (
                ("messages", self._deliver_messages),
                ("situations", self._evaluate_situations),
                ("creates", self._create_entries),
                ("tick", self._tick),
            ):
                if self._blocked_reason is None and not self._guarded(name, lambda step=step: step(report)):
                    break
        report.blocked_reason = self._blocked_reason
        self._heartbeat(report)
        return report

    def _forget_old_requests(self) -> None:
        """Counts unused for a day are forgotten; keep memory bounded.

        A key is forgotten by when it was last used, not by its cutoff: a cutoff older than a day
        that is still being checked (after a long stop) keeps its count, so it still ends.
        """

        oldest = self._config.clock() - _OPEN_CUTOFF_LIMIT
        for key in [key for key, used in self._used.items() if used < oldest]:
            self._forget(key)

    def _count(self, counts: dict[tuple[str, datetime], int], key: tuple[str, datetime]) -> None:
        counts[key] = counts.get(key, 0) + 1
        self._used[key] = self._config.clock()

    def _forget(self, key: tuple[str, datetime]) -> None:
        self._refreshes.pop(key, None)
        self._reads.pop(key, None)
        self._used.pop(key, None)

    def _read_enabled_coins_safely(self) -> frozenset[str] | None:
        try:
            return self._read_enabled_coins()
        except Exception as exc:  # noqa: BLE001 - an unreadable setting stops entries, never the loop.
            _LOGGER.warning("enabled coins cannot be read: %s", type(exc).__name__)
            return None

    # Error boundary -------------------------------------------------------

    def _guarded(self, name: str, step: Callable[[], Any]) -> bool:
        try:
            step()
        except OperationalError as exc:
            _LOGGER.warning("%s step failed, it will be repeated: %s", name, type(exc).__name__)
            self._transient_failures[name] = self._transient_failures.get(name, 0) + 1
            if self._transient_failures[name] >= _MAX_TRANSIENT_FAILURES:
                self._block(f"{name}:{type(exc).__name__}")
            return False
        except Exception as exc:  # noqa: BLE001 - an unknown failure must stop new entries, not supervision.
            self._block(f"{name}:{describe_failure(exc)}")
            return False
        self._transient_failures.pop(name, None)
        return True

    def _block(self, reason: str) -> None:
        if self._blocked_reason is None:
            self._blocked_reason = reason
            _LOGGER.error("canonical chain is blocked until restart: %s", reason)

    # Steps ----------------------------------------------------------------

    def _start(self) -> None:
        """A saved LIVE state says nothing about what happened while the process was down."""

        now = _text_time(self._config.clock())
        with PostgresUnitOfWork(self._factory) as uow:
            portfolio = self._portfolio(uow.connection)
            portfolio.bootstrap(at=now)
            portfolio.distrust(at=now, reason_code="PROCESS_START")

    def _supervise(self, report: LoopReport) -> None:
        report.supervision = self._pump.supervise()
        with PostgresUnitOfWork(self._factory) as uow:
            report.attention = [
                ledger.tranche_id
                for ledger in LifecycleTrancheStore(uow.connection).list_open()
                if ledger.state == "MANUAL_INTERVENTION_REQUIRED"
            ]
            if self._started:
                self._stop_coins(uow.connection, report.supervision.problem_symbols, reason_code="ORDER_FACTS_UNAVAILABLE")

    def _monitor_pending_entries(self, report: LoopReport) -> None:
        cutoff = _floor(self._config.clock())
        with PostgresUnitOfWork(self._factory) as uow:
            pending = LifecycleSetSyncStore(uow.connection).list_pending()
        for item in pending:
            self._guarded(
                f"pending_monitor:{item.symbol}", lambda item=item: self._monitor_pending_entry(item, cutoff, report)
            )

    def _monitor_pending_entry(self, item: LifecycleSetSyncRecord, latest: datetime, report: LoopReport) -> None:
        """One cutoff per cycle, so a long backlog never delays supervision.

        With a backlog the present market is checked first, then the missed cutoffs in order. Missing
        data never cancels a placed order: that cutoff stays open and is checked when its data
        arrives (v1.2.20 section 4.2).
        """

        self._recheck_open_cutoffs(item, latest, report)
        with PostgresUnitOfWork(self._factory) as uow:
            chain = self._chain(uow.connection)
            cutoff = chain.next_pending_cutoff(placed=item.payload, latest=latest)
            if cutoff is None:
                return
            ahead = cutoff < latest and self._checked_ahead.get(item.decision_cycle_id) != latest
            if ahead:
                cutoff = latest
            condition_ids = chain.pending_condition_ids(placed=item.payload)
        observations = self._observations(item.symbol, cutoff, condition_ids, key=item.decision_cycle_id)
        if observations is _LATE:
            return
        if observations is None:
            if ahead:
                # The newest cutoff is reached in order later; the backlog goes on meanwhile.
                self._checked_ahead[item.decision_cycle_id] = latest
                return
            with PostgresUnitOfWork(self._factory) as uow:
                unchecked = self._chain(uow.connection).defer_pending_cutoff(
                    placed=item.payload, cutoff=cutoff, latest=latest
                )
            if unchecked:
                self._notify_unchecked(item)
            return
        with PostgresUnitOfWork(self._factory) as uow:
            self._chain(uow.connection).monitor_pending_entry(
                placed=item.payload, cutoff=cutoff, observations=observations, ahead=ahead
            )
        if ahead:
            self._checked_ahead[item.decision_cycle_id] = latest
        report.pending_checks += 1

    def _recheck_open_cutoffs(self, item: LifecycleSetSyncRecord, latest: datetime, report: LoopReport) -> None:
        """Open cutoffs of a placed order; requests to the market stay bounded.

        Per cycle at most `_OPEN_CUTOFF_READS` of them are read and one of them is requested again,
        and each one is requested again at most `_DATA_REQUESTS` times; later cycles only read.
        Cutoffs that may still be requested come first; among the rest the least read come first, so
        cutoffs whose requests are used up take turns and never hold back newer ones.
        """

        with PostgresUnitOfWork(self._factory) as uow:
            chain = self._chain(uow.connection)
            open_cutoffs = chain.open_pending_cutoffs(placed=item.payload)
            condition_ids = chain.pending_condition_ids(placed=item.payload) if open_cutoffs else ()
        requested, read = False, 0
        open_cutoffs = sorted(
            open_cutoffs,
            key=lambda cutoff: (
                self._refreshes.get((item.decision_cycle_id, cutoff), 0) >= _DATA_REQUESTS,
                self._reads.get((item.decision_cycle_id, cutoff), 0),
                cutoff,
            ),
        )
        for cutoff in open_cutoffs:
            key = (item.decision_cycle_id, cutoff)
            if cutoff < latest - _OPEN_CUTOFF_LIMIT:
                # Given up without any cancel (v1.2.20 section 4.2): it is not requested again.
                _LOGGER.warning("pending check gave up a cutoff without data: %s %s", item.decision_cycle_id, cutoff)
                with PostgresUnitOfWork(self._factory) as uow:
                    self._chain(uow.connection).close_pending_cutoff(placed=item.payload, cutoff=cutoff)
                self._forget(key)
                continue
            if read >= _OPEN_CUTOFF_READS:
                continue
            read += 1
            self._count(self._reads, key)
            observations = self._situations.pending_observations(
                symbol=item.symbol, cutoff=cutoff, condition_ids=condition_ids
            )
            if observations is None:
                if not requested and self._refreshes.get(key, 0) < _DATA_REQUESTS:
                    self._count(self._refreshes, key)
                    self._situations.refresh(symbol=item.symbol, cutoff=cutoff)
                    requested = True
                continue
            self._forget(key)
            with PostgresUnitOfWork(self._factory) as uow:
                chain = self._chain(uow.connection)
                # Checked as a cutoff ahead: it changes no order of the others, only an INVALID counts.
                chain.monitor_pending_entry(placed=item.payload, cutoff=cutoff, observations=observations, ahead=True)
                chain.close_pending_cutoff(placed=item.payload, cutoff=cutoff)
            report.pending_checks += 1

    def _observations(self, symbol: str, cutoff: datetime, condition_ids, *, key: str):
        """Observations of one cutoff, None when its data stays missing, or _LATE while waiting for it.

        The data is requested again up to three times. Within 60 seconds after the cutoff nothing is
        decided (v1.2.20 section 4); the wait never blocks the loop.
        """

        observations = self._situations.pending_observations(symbol=symbol, cutoff=cutoff, condition_ids=condition_ids)
        if observations is not None:
            self._forget((key, cutoff))
            return observations
        count = self._refreshes.get((key, cutoff), 0)
        if count < _DATA_REQUESTS:
            self._count(self._refreshes, (key, cutoff))
            self._situations.refresh(symbol=symbol, cutoff=cutoff)
            observations = self._situations.pending_observations(
                symbol=symbol, cutoff=cutoff, condition_ids=condition_ids
            )
            if observations is not None:
                self._forget((key, cutoff))
                return observations
        if count + 1 < _DATA_REQUESTS or self._config.clock() < cutoff + _DATA_WAIT:
            return _LATE
        self._forget((key, cutoff))
        return None

    def _notify_unchecked(self, item: LifecycleSetSyncRecord) -> None:
        key = f"unchecked:{self._config.portfolio_id}:{item.decision_cycle_id}"
        if key in self._notified:
            return
        try:
            self._config.notify(
                dedupe_key=key,
                title="Ордер на вход не проверяется",
                body=(
                    f"Ордер на вход по {item.symbol} стоит на бирже, но данных рынка для проверки его условий "
                    "нет уже две 5-минутные отметки подряд. Ордер не снят; он будет проверен, когда данные придут."
                ),
            )
        except Exception as exc:  # noqa: BLE001 - a missing message never changes the order.
            _LOGGER.error("owner message could not be written: %s", type(exc).__name__)
            return
        self._notified.add(key)

    def _deliver_safety_messages(self) -> None:
        for consumer, message_type in _SAFETY_MESSAGES:
            messages = []
            self._guarded(
                f"{message_type}:claim",
                lambda: messages.extend(
                    self._client.claim_outbox(
                        consumer=consumer,
                        worker_id=self._worker.worker_id,
                        limit=100,
                        lock_seconds=60,
                        message_type=message_type,
                    )
                ),
            )
            for message in messages:
                self._guarded(message_type, lambda message=message: self._client.dispatch_claimed(message))

    def _deliver_order_events(self, report: LoopReport) -> None:
        """Portfolio applies every known fact before it decides about any coin."""

        while messages := self._client.claim_outbox(
            consumer="Portfolio",
            worker_id=self._worker.worker_id,
            limit=100,
            lock_seconds=60,
            message_type="ORDER_EVENT",
        ):
            for message in messages:
                self._client.dispatch_claimed(message)
                report.messages += 1
        with PostgresUnitOfWork(self._factory) as uow:
            waiting = {symbol for symbol, _ in self._undelivered_events(uow.connection)}
            self._stop_coins(uow.connection, waiting, reason_code="ORDER_EVENTS_NOT_APPLIED")

    def _deliver_messages(self, report: LoopReport) -> None:
        self._deliver_order_events(report)
        result = self._worker.process_once()
        report.messages += result.claimed
        if result.blocked:
            self._block(f"messages:{result.detail}")

    def _evaluate_situations(self, report: LoopReport) -> None:
        """Once per coin and cutoff. A closed coin is tried again in the next cycle.

        If it opened after the cutoff, the match is refused: an epoch never uses older facts.
        When the market facts of the cutoff are missing, the cutoff is tried again in the next
        cycles until the next cutoff begins; only then is it recorded as unavailable and counted.
        """

        cutoff = _floor(self._config.clock())
        for symbol in self._symbols:
            if symbol in self._evaluated and cutoff <= self._evaluated[symbol]:
                continue
            pending = self._unresolved.get(symbol)
            if pending is not None and pending.cutoff < cutoff:
                del self._unresolved[symbol]
                self._given_up[symbol] = self._given_up.get(symbol, 0) + 1
                _LOGGER.warning(
                    "market facts of %s at %s never arrived: %s", symbol, _text_time(pending.cutoff), pending.reason_code
                )
                with PostgresUnitOfWork(self._factory) as uow:
                    self._chain(uow.connection).apply_situation(pending)
                self._evaluated[symbol] = pending.cutoff
            with PostgresUnitOfWork(self._factory) as uow:
                if not self._chain(uow.connection).needs_evaluation(symbol=symbol):
                    continue
            situation = self._situations.evaluate(symbol=symbol, cutoff=cutoff)
            if situation.reason_code in _RETRIED_SITUATION_REASONS:
                self._unresolved[symbol] = situation
                continue
            self._unresolved.pop(symbol, None)
            with PostgresUnitOfWork(self._factory) as uow:
                if self._chain(uow.connection).apply_situation(situation) == "matched":
                    report.matches.append(symbol)
            self._evaluated[symbol] = cutoff

    def given_up_cutoffs(self) -> dict[str, int]:
        """Per coin: cutoffs whose market facts never arrived before the next cutoff began."""

        return dict(self._given_up)

    def _create_entries(self, report: LoopReport) -> None:
        submission = self._pump.submit_ready(
            permission=lambda ledger: self._entry_permission(ledger, report),
            refusal=self._create_refusal,
        )
        report.created = submission.created
        report.waiting = submission.waiting
        if submission.problem_symbols:
            with PostgresUnitOfWork(self._factory) as uow:
                self._stop_coins(uow.connection, submission.problem_symbols, reason_code="SUBMISSION_OUTCOME_UNKNOWN")

    def _entry_permission(self, ledger: TrancheLedger, report: LoopReport) -> EntryPermission:
        """Portfolio answers for the coin, Set for the market; one cutoff per cycle, oldest first."""

        symbol, latest = ledger.identity["symbol"], _floor(self._config.clock())
        with PostgresUnitOfWork(self._factory) as uow:
            enabled = self._portfolio(uow.connection).coin_enabled(symbol)
            if enabled is None:
                return EntryPermission(EntryDecision.WAIT, "TRADING_RULES_UNAVAILABLE")
            if not enabled:
                return EntryPermission(EntryDecision.END, "COIN_DISABLED")
            check = self._chain(uow.connection).entry_check(ledger, latest=latest)
        if check.next_cutoff is not None:
            observations = self._observations(
                symbol, check.next_cutoff, check.condition_ids, key=ledger.identity["decision_cycle_id"]
            )
            if observations is _LATE:
                return EntryPermission(EntryDecision.WAIT, "SITUATION_DATA_LATE")
            with PostgresUnitOfWork(self._factory) as uow:
                chain = self._chain(uow.connection)
                if observations is None:
                    chain.defer_entry_check(ledger, cutoff=check.next_cutoff)
                else:
                    chain.record_entry_check(ledger, cutoff=check.next_cutoff, observations=observations)
                check = chain.entry_check(ledger, latest=latest)
            report.pending_checks += 1
        if check.validity is F013PendingValidity.INVALID:
            return EntryPermission(EntryDecision.END, "SITUATION_INVALID")
        if check.validity is not F013PendingValidity.VALID:
            return EntryPermission(EntryDecision.END, "SITUATION_UNAVAILABLE")
        if check.next_cutoff is not None:
            return EntryPermission(EntryDecision.WAIT, "SITUATION_CHECK_BEHIND")
        if check.deferred:
            return EntryPermission(EntryDecision.WAIT, "SITUATION_DEFERRED")
        return EntryPermission(EntryDecision.SEND)

    def _create_refusal(self, connection, ledger: TrancheLedger) -> str | None:
        """Everything that must hold at the moment of the create call, from stored facts only."""

        symbol, portfolio = ledger.identity["symbol"], self._portfolio(connection)
        events = self._undelivered_events(connection)
        # An unapplied result may reach the daily loss limit; any other event concerns its coin only.
        if any(realized or event_symbol == symbol.upper() for event_symbol, realized in events):
            return "ORDER_EVENTS_NOT_APPLIED"
        if portfolio.coin_enabled(symbol) is not True:
            return "COIN_NOT_ENABLED"
        check = self._chain(connection).entry_check(ledger, latest=_floor(self._config.clock()))
        if check.validity is not F013PendingValidity.VALID or check.next_cutoff is not None:
            return "SITUATION_CHECK_BEHIND"
        if check.deferred:
            return "SITUATION_DEFERRED"
        if portfolio.state().health_of(symbol) is not PortfolioHealth.LIVE:
            return "ACCOUNT_NOT_CONFIRMED"
        return None

    def _tick(self, report: LoopReport) -> None:
        now = _text_time(self._config.clock())
        with PostgresUnitOfWork(self._factory) as uow:
            portfolio = self._portfolio(uow.connection)
            portfolio.state()
            boundary = portfolio.unproven_day_boundary(at=now)
        # The account is read outside every transaction, so a slow network call holds no locks.
        capital = None if boundary is None else self._wallet_capital(boundary)
        with PostgresUnitOfWork(self._factory) as uow:
            self._portfolio(uow.connection).ensure_day(
                at=now, wallet_capital_at=lambda instant: capital if instant == boundary else None
            )
        self._confirm(report)
        with PostgresUnitOfWork(self._factory) as uow:
            portfolio = self._portfolio(uow.connection)
            portfolio.publish_coins(at=now)
            state = portfolio.state()
            report.portfolio_live = state.health is PortfolioHealth.LIVE
            report.unconfirmed_coins = [
                coin.symbol for coin in state.coins if coin.health is not PortfolioHealth.LIVE
            ]

    def _wallet_capital(self, instant: datetime) -> Decimal | None:
        """Wallet capital at the day boundary; a failed read is missing, never a blocked loop."""

        try:
            return self._account.wallet_capital_at(instant)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("wallet capital is not read: %s", describe_failure(exc))
            return None

    def _confirm(self, report: LoopReport) -> None:
        """The supervision of this same cycle has just read every open tranche."""

        with PostgresUnitOfWork(self._factory) as uow:
            state = self._portfolio(uow.connection).state()
        # An attempt recorded as failed may still have reached the exchange.
        if not state.fully_confirmed:
            late = self._pump.recheck_failed()
            if late:
                with PostgresUnitOfWork(self._factory) as uow:
                    self._stop_coins(uow.connection, late, reason_code="LATE_ORDER_FOUND")
                return
        if report.created:
            return
        # The revision from before the snapshot: a change in between voids the comparison.
        with PostgresUnitOfWork(self._factory) as uow:
            read_revision = self._portfolio(uow.connection).state().revision
        snapshot = self._account_snapshot()
        with PostgresUnitOfWork(self._factory) as uow:
            portfolio = self._portfolio(uow.connection)
            state = portfolio.state()
            open_orders = {item.client_order_id: item for item in LifecycleTrancheStore(uow.connection).list_open()}
            # Coins whose facts this cycle cannot settle are neither compared nor confirmed.
            unresolved = set(report.supervision.problem_symbols)
            unresolved |= {symbol for symbol, _ in self._undelivered_events(uow.connection)}
            unresolved |= {
                open_orders[item.target_client_order_id].identity["symbol"].upper()
                for item in LifecycleSubmissionStore(uow.connection).unresolved()
                if item.lifecycle_state in {"SUBMITTING", "SUBMISSION_UNCERTAIN"}
                and item.target_client_order_id in open_orders
            }
            # Sides on which the bot itself has a live order or sent a create call (v1.2.20 section 1.4).
            # An entry that was never sent explains nothing on the account. The ledger stays
            # READY_TO_SUBMIT while its create call is in flight, so the submission row decides.
            sent = {
                item.target_client_order_id
                for item in LifecycleSubmissionStore(uow.connection).unresolved()
                if item.lifecycle_state != "READY_TO_SUBMIT" or item.dispatch_attempts > 0
            }
            bot_sides = {
                (ledger.identity["symbol"].upper(), ledger.direction)
                for ledger in (
                    *open_orders.values(),
                    *recent_failed_dispatches(uow.connection, now=self._config.clock()),
                )
                if ledger.state != "READY_TO_SUBMIT" or ledger.client_order_id in sent
            }
            comparison = portfolio.confirm(
                snapshot,
                at=_text_time(self._config.clock()),
                uncertain_symbols=unresolved,
                bot_sides=bot_sides,
                read_revision=read_revision,
                seen=self._differences,
            )
        self._differences = comparison.differences
        if comparison.unexplained:
            self._notify_unexplained(comparison.unexplained)

    def _notify_unexplained(self, unexplained: tuple[tuple[str, str, str, str], ...]) -> None:
        """One message per incident, after the stop is committed; a failed write never blocks the loop."""

        for symbol, side, position, entry in unexplained:
            key = f"unexplained:{self._config.portfolio_id}:{symbol}:{side}:{position}:{entry}"
            if key in self._notified:
                continue
            try:
                self._config.notify(
                    dedupe_key=key,
                    title="Новые входы остановлены",
                    body=(
                        f"На счёте есть позиция или ордер, которые бот не может объяснить: {symbol} {side}, "
                        f"позиция {position}, ордер на вход {entry}. Новые входы по всем монетам стоят, "
                        "пока это не исчезнет. Открытые позиции сохраняют защиту."
                    ),
                )
            except Exception as exc:  # noqa: BLE001 - the stop is already in force; the message is retried.
                _LOGGER.error("owner message could not be written: %s", type(exc).__name__)
                continue
            self._notified.add(key)

    def _account_snapshot(self):
        """A missing or incomplete reading is repeated before the account counts as unreadable."""

        snapshot = None
        for attempt in range(self._read_attempts):
            if attempt:
                self._read_pause()
            try:
                snapshot = self._account.snapshot()
            except Exception as exc:  # noqa: BLE001 - a failed reading is a missing reading.
                _LOGGER.warning("account reading failed: %s", type(exc).__name__)
                snapshot = None
            if snapshot is not None and snapshot.complete:
                break
        return snapshot

    # Shared ---------------------------------------------------------------

    def _chain(self, connection) -> CanonicalChain:
        return CanonicalChain(connection, self._config)

    def _portfolio(self, connection) -> CanonicalPortfolio:
        return self._config.portfolio(connection)

    def _undelivered_events(self, connection) -> tuple[tuple[str, bool], ...]:
        return DurableMessageStore(connection).undelivered_order_events(consumer="Portfolio")

    def _stop_coins(self, connection, symbols, *, reason_code: str) -> None:
        """Each coin stops on its own; a coin the portfolio does not know makes the account unknown."""

        portfolio, at = self._portfolio(connection), _text_time(self._config.clock())
        for symbol in sorted(symbols):
            if not portfolio.stop_coin(symbol=symbol, at=at, reason_code=reason_code):
                portfolio.distrust(at=at, reason_code=reason_code)

    def _heartbeat(self, report: LoopReport) -> None:
        if report.blocked_reason is not None:
            status, detail = "BLOCKED", report.blocked_reason
        elif report.attention:
            status, detail = "DEGRADED", "manual_intervention:" + ",".join(report.attention)
        else:
            status, detail = "RUNNING", "portfolio_live" if report.portfolio_live else "portfolio_not_confirmed"
        try:
            self._heartbeats.record_heartbeat(
                RuntimeHeartbeat(
                    component=CANONICAL_LOOP_COMPONENT,
                    status=status,
                    observed_at=_text_time(self._config.clock()),
                    detail=detail,
                    metadata={
                        "manual_intervention": ",".join(report.attention),
                        "supervision_failures": ",".join(report.supervision.failures),
                        "waiting": ",".join(report.waiting),
                        "unconfirmed_coins": ",".join(report.unconfirmed_coins),
                    },
                )
            )
        except Exception as exc:  # noqa: BLE001 - a lost status record must not stop supervision.
            _LOGGER.error("heartbeat was not stored: %s", describe_failure(exc))


# Missing market facts, not a market answer: the cutoff is asked again while it is the newest one.
_RETRIED_SITUATION_REASONS = frozenset({"MARKET_INPUTS_UNAVAILABLE", "MARKET_SOURCE_FAILED"})


def _floor(value: datetime) -> datetime:
    value = value.astimezone(UTC)
    return value - (value - datetime(1970, 1, 1, tzinfo=UTC)) % CUTOFF


def _text_time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


__all__ = ["CANONICAL_LOOP_COMPONENT", "CanonicalLoop", "LoopReport"]
