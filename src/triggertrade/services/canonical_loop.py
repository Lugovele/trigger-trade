"""Host loop of the canonical chain (docs/architecture/CANONICAL_CHAIN_WIRING_PLAN_V1.md, section 6.4)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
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
)
from triggertrade.services.canonical_portfolio import CanonicalPortfolio
from triggertrade.services.canonical_situation import SituationEvaluator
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
    ) -> None:
        self._factory = factory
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
        )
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
        self._checked_ahead: dict[str, datetime] = {}
        # Unexplained differences of the previous account comparison. A restart needs none of them.
        self._differences: dict[str, Any] = {}

    @property
    def blocked_reason(self) -> str | None:
        return self._blocked_reason

    def run_forever(self, *, stop: threading.Event, poll_seconds: float = 2.0) -> None:
        while not stop.is_set():
            self.run_once()
            stop.wait(poll_seconds)

    def run_once(self) -> LoopReport:
        report = LoopReport()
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
            if self._started and not report.supervision.facts_complete:
                self._distrust(uow.connection, reason_code="EXCHANGE_FACTS_UNAVAILABLE")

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

        With a backlog the present market is checked first, then the missed cutoffs in order.
        """

        with PostgresUnitOfWork(self._factory) as uow:
            chain = self._chain(uow.connection)
            cutoff = chain.next_pending_cutoff(placed=item.payload, latest=latest)
            if cutoff is None:
                return
            ahead = cutoff < latest and self._checked_ahead.get(item.decision_cycle_id) != latest
            if ahead:
                cutoff = latest
            condition_ids = chain.pending_condition_ids(placed=item.payload)
        observations = self._situations.pending_observations(
            symbol=item.symbol, cutoff=cutoff, condition_ids=condition_ids
        )
        with PostgresUnitOfWork(self._factory) as uow:
            self._chain(uow.connection).monitor_pending_entry(
                placed=item.payload, cutoff=cutoff, observations=observations, ahead=ahead
            )
        if ahead:
            self._checked_ahead[item.decision_cycle_id] = latest
        report.pending_checks += 1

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
            if self._order_events_wait(uow.connection):
                self._distrust(uow.connection, reason_code="ORDER_EVENTS_NOT_APPLIED")

    def _deliver_messages(self, report: LoopReport) -> None:
        self._deliver_order_events(report)
        result = self._worker.process_once()
        report.messages += result.claimed
        if result.blocked:
            self._block(f"messages:{result.detail}")

    def _evaluate_situations(self, report: LoopReport) -> None:
        """Once per coin and cutoff. A closed coin is tried again in the next cycle.

        If it opened after the cutoff, the match is refused: an epoch never uses older facts.
        """

        cutoff = _floor(self._config.clock())
        for symbol in self._symbols:
            if symbol in self._evaluated and cutoff <= self._evaluated[symbol]:
                continue
            with PostgresUnitOfWork(self._factory) as uow:
                if not self._chain(uow.connection).needs_evaluation(symbol=symbol):
                    continue
            situation = self._situations.evaluate(symbol=symbol, cutoff=cutoff)
            with PostgresUnitOfWork(self._factory) as uow:
                if self._chain(uow.connection).apply_situation(situation) == "matched":
                    report.matches.append(symbol)
            self._evaluated[symbol] = cutoff

    def _create_entries(self, report: LoopReport) -> None:
        submission = self._pump.submit_ready(
            permission=lambda ledger: self._entry_permission(ledger, report),
            refusal=self._create_refusal,
        )
        report.created = submission.created
        report.waiting = submission.waiting
        if not submission.facts_complete:
            with PostgresUnitOfWork(self._factory) as uow:
                self._distrust(uow.connection, reason_code="SUBMISSION_OUTCOME_UNKNOWN")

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
            observations = self._situations.pending_observations(
                symbol=symbol, cutoff=check.next_cutoff, condition_ids=check.condition_ids
            )
            with PostgresUnitOfWork(self._factory) as uow:
                chain = self._chain(uow.connection)
                chain.record_entry_check(ledger, cutoff=check.next_cutoff, observations=observations)
                check = chain.entry_check(ledger, latest=latest)
            report.pending_checks += 1
        if check.validity is F013PendingValidity.INVALID:
            return EntryPermission(EntryDecision.END, "SITUATION_INVALID")
        if check.validity is not F013PendingValidity.VALID:
            return EntryPermission(EntryDecision.END, "SITUATION_UNAVAILABLE")
        if check.next_cutoff is not None:
            return EntryPermission(EntryDecision.WAIT, "SITUATION_CHECK_BEHIND")
        return EntryPermission(EntryDecision.SEND)

    def _create_refusal(self, connection, ledger: TrancheLedger) -> str | None:
        """Everything that must hold at the moment of the create call, from stored facts only."""

        symbol, portfolio = ledger.identity["symbol"], self._portfolio(connection)
        if self._order_events_wait(connection):
            return "ORDER_EVENTS_NOT_APPLIED"
        if portfolio.coin_enabled(symbol) is not True:
            return "COIN_NOT_ENABLED"
        check = self._chain(connection).entry_check(ledger, latest=_floor(self._config.clock()))
        if check.validity is not F013PendingValidity.VALID or check.next_cutoff is not None:
            return "SITUATION_CHECK_BEHIND"
        if portfolio.state().health_of(symbol) is not PortfolioHealth.LIVE:
            return "ACCOUNT_NOT_CONFIRMED"
        return None

    def _tick(self, report: LoopReport) -> None:
        now = _text_time(self._config.clock())
        with PostgresUnitOfWork(self._factory) as uow:
            portfolio = self._portfolio(uow.connection)
            portfolio.state()
            portfolio.ensure_day(at=now, wallet_capital_at=self._account.wallet_capital_at)
        self._confirm(report)
        with PostgresUnitOfWork(self._factory) as uow:
            portfolio = self._portfolio(uow.connection)
            portfolio.publish_coins(at=now)
            state = portfolio.state()
            report.portfolio_live = state.health is PortfolioHealth.LIVE
            report.unconfirmed_coins = [
                coin.symbol for coin in state.coins if coin.health is not PortfolioHealth.LIVE
            ]

    def _confirm(self, report: LoopReport) -> None:
        """The supervision of this same cycle has just read every open tranche."""

        with PostgresUnitOfWork(self._factory) as uow:
            state = self._portfolio(uow.connection).state()
            events_wait = self._order_events_wait(uow.connection)
        # An attempt recorded as failed may still have reached the exchange.
        if not state.fully_confirmed and self._pump.recheck_failed():
            with PostgresUnitOfWork(self._factory) as uow:
                self._distrust(uow.connection, reason_code="LATE_ORDER_FOUND")
            return
        if events_wait or report.created or not report.supervision.facts_complete:
            return
        snapshot = self._account.snapshot()
        with PostgresUnitOfWork(self._factory) as uow:
            portfolio = self._portfolio(uow.connection)
            portfolio.state()
            open_orders = {item.client_order_id for item in LifecycleTrancheStore(uow.connection).list_open()}
            uncertain = any(
                item.lifecycle_state in {"SUBMITTING", "SUBMISSION_UNCERTAIN"}
                and item.target_client_order_id in open_orders
                for item in LifecycleSubmissionStore(uow.connection).unresolved()
            )
            self._differences = portfolio.confirm(
                snapshot,
                at=_text_time(self._config.clock()),
                uncertain_submissions=uncertain,
                read_revision=state.revision,
                seen=self._differences,
            )

    # Shared ---------------------------------------------------------------

    def _chain(self, connection) -> CanonicalChain:
        return CanonicalChain(connection, self._config)

    def _portfolio(self, connection) -> CanonicalPortfolio:
        return self._config.portfolio(connection)

    def _order_events_wait(self, connection) -> bool:
        return DurableMessageStore(connection).has_undelivered(consumer="Portfolio", message_type="ORDER_EVENT")

    def _distrust(self, connection, *, reason_code: str) -> None:
        self._portfolio(connection).distrust(at=_text_time(self._config.clock()), reason_code=reason_code)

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


def _floor(value: datetime) -> datetime:
    value = value.astimezone(UTC)
    return value - (value - datetime(1970, 1, 1, tzinfo=UTC)) % CUTOFF


def _text_time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


__all__ = ["CANONICAL_LOOP_COMPONENT", "CanonicalLoop", "LoopReport"]
