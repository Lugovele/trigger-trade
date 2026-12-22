"""Lifecycle side of the canonical chain: submit once, observe, cancel, reconcile."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
import logging
from pathlib import Path
from typing import Any
from uuid import uuid4

from triggertrade.api_adapter_gateway.native_profile import NativeProfileConformanceReport
from triggertrade.execution.canonical_port import (
    CanonicalExecutionPort,
    EntryOrder,
    EntryStatus,
    HardExecutionFacts,
    OrderObservation,
    OrderPresence,
    SubmitOutcome,
    SubmitResult,
)
from triggertrade.execution.simulated_exchange import SimulatedExchange
from triggertrade.lifecycle_tranche_ledger import (
    TrancheLedger,
    apply_observation,
    late_order_found,
    submission_failed,
)
from triggertrade.persistence.lifecycle_submission_store import LifecycleSubmissionRecord, LifecycleSubmissionStore
from triggertrade.persistence.lifecycle_tranche_store import LifecycleTrancheStore, StoredTranche
from triggertrade.persistence.order_spec_store import OrderSpecStore
from triggertrade.persistence.postgres import PostgresConnectionFactory, PostgresPersistenceError, PostgresUnitOfWork


_LOGGER = logging.getLogger(__name__)
_READY = "READY_TO_SUBMIT"
_IN_FLIGHT = frozenset({"SUBMITTING", "SUBMISSION_UNCERTAIN"})
# How long a create call that was recorded as failed may still turn up at the exchange. The venue
# rejects a request older than its receive window, so this is generous; afterwards such an order is
# not the bot's and stops the account (v1.2.20 section 1.4).
FAILED_ATTEMPT_WINDOW = timedelta(hours=1)


class ExecutionIntegrityConflict(PostgresPersistenceError):
    """Raised when the ledger and the submission row contradict each other."""


@dataclass
class PumpReport:
    created: int = 0
    observed: int = 0
    unreadable: int = 0
    # Create calls whose outcome is still unknown.
    unresolved: int = 0
    waiting: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    # Coins whose facts are incomplete in this cycle; only these coins wait (v1.2.20 section 1.2).
    problem_symbols: set[str] = field(default_factory=set)

    @property
    def facts_complete(self) -> bool:
        return not (self.unreadable or self.unresolved or self.failures)


class EntryDecision(StrEnum):
    SEND = "SEND"
    WAIT = "WAIT"
    END = "END"


@dataclass(frozen=True)
class EntryPermission:
    """Answer of Portfolio and Set about one authorized entry that was not sent yet."""

    decision: EntryDecision
    reason_code: str | None = None


class LifecycleExecutionPump:
    """Network calls happen outside transactions; decisions happen inside them."""

    def __init__(
        self,
        factory: PostgresConnectionFactory,
        port: CanonicalExecutionPort,
        *,
        clock: Callable[[], datetime],
        conformance: NativeProfileConformanceReport | None = None,
        read_attempts: int = 3,
        read_pause: Callable[[], None] = lambda: None,
        entries_enabled: bool = True,
    ) -> None:
        self._factory = factory
        self._port = port
        # Observe-only (demo plan section 2.4): an entry that could be sent ends at once as
        # CREATES_NOT_ENABLED, so it holds no capital and no coin slot.
        self._entries_enabled = entries_enabled
        self._clock = clock
        self._conformance = conformance
        # A lookup without an answer is repeated; a create or cancel call never is (v1.2.20 section 3).
        self._read_attempts = max(1, read_attempts)
        self._read_pause = read_pause

    # Supervision ----------------------------------------------------------

    def supervise(self) -> PumpReport:
        """Look up, cancel and reconcile. Runs even when new entries are stopped."""

        report = PumpReport()
        with PostgresUnitOfWork(self._factory) as uow:
            tranches = LifecycleTrancheStore(uow.connection).list_open()
        for ledger in tranches:
            try:
                self._supervise_one(ledger, report)
            except Exception as exc:  # noqa: BLE001 - one tranche must not stop supervision of the others.
                _LOGGER.error("tranche supervision failed: %s %s", ledger.tranche_id, describe_failure(exc))
                report.failures.append(f"{ledger.tranche_id}:{type(exc).__name__}")
                report.problem_symbols.add(ledger.identity["symbol"].upper())
        return report

    def _supervise_one(self, ledger: TrancheLedger, report: PumpReport) -> None:
        submission = self._submission(ledger)
        if submission.lifecycle_state == _READY:
            if ledger.cancel_request is not None:
                self._fail_before_create(ledger, reason_code="CANCELLED_BEFORE_SUBMISSION")
            return
        observation = self._observe(ledger)
        if ledger.cancel_request is not None and observation.entry_status is EntryStatus.WORKING:
            self._port.cancel_entry(symbol=ledger.identity["symbol"], client_order_id=ledger.client_order_id)
            observation = self._observe(ledger)
        report.observed += 1
        if observation.presence is OrderPresence.UNKNOWN:
            report.unreadable += 1
            report.problem_symbols.add(ledger.identity["symbol"].upper())
        self._record(ledger, observation, report)

    def _observe(self, ledger: TrancheLedger) -> OrderObservation:
        for attempt in range(self._read_attempts):
            if attempt:
                self._read_pause()
            try:
                observation = self._port.observe(
                    symbol=ledger.identity["symbol"], client_order_id=ledger.client_order_id
                )
            except Exception as exc:  # noqa: BLE001 - a failed lookup is an unknown outcome.
                _LOGGER.warning("order lookup failed: %s", describe_failure(exc))
                observation = OrderObservation(
                    presence=OrderPresence.UNKNOWN, observed_at=self._clock(), reason_code="LOOKUP_FAILED"
                )
            if observation.presence is not OrderPresence.UNKNOWN:
                break
        return observation

    def _record(self, ledger: TrancheLedger, observation: OrderObservation, report: PumpReport) -> None:
        with PostgresUnitOfWork(self._factory) as uow:
            stored, submission = self._locked(uow.connection, ledger)
            if stored.ledger.terminal:
                return
            submissions = LifecycleSubmissionStore(uow.connection)
            if observation.presence is not OrderPresence.FOUND:
                if submission.lifecycle_state == "SUBMITTING":
                    submissions.mark_uncertain(
                        submission_intent_id=submission.submission_intent_id,
                        dispatch_cutpoint_id=submission.last_dispatch_cutpoint_id,
                        uncertain_at=_text_time(observation.observed_at),
                        error_code=observation.reason_code or "LOOKUP_REQUIRED",
                    )
                if submission.lifecycle_state in _IN_FLIGHT and not self._absence_is_final(submission, observation):
                    report.unresolved += 1
                    report.problem_symbols.add(ledger.identity["symbol"].upper())
                    return
            step = apply_observation(stored.ledger, observation)
            if step.ledger.state == "SUBMISSION_FAILED":
                step.ledger = replace(step.ledger, failed_cutpoint_id=submission.last_dispatch_cutpoint_id)
            if submission.lifecycle_state in _IN_FLIGHT and step.ledger.exchange_order_id is not None:
                submissions.mark_submitted(
                    submission_intent_id=submission.submission_intent_id,
                    exchange_order_id=step.ledger.exchange_order_id,
                    exchange_status="ACCEPTED",
                )
            LifecycleTrancheStore(uow.connection).save(stored, step)

    def _absence_is_final(self, submission: LifecycleSubmissionRecord, observation: OrderObservation) -> bool:
        """A create call that is still travelling must not be mistaken for a missing order."""

        if observation.presence is not OrderPresence.ABSENT or submission.last_dispatch_started_at is None:
            return False
        started = _parse(submission.last_dispatch_started_at)
        return observation.observed_at > started + self._port.receive_window + self._port.visibility_margin

    def recheck_failed(self) -> set[str]:
        """Look up failed attempts again; called while Portfolio is not confirmed. Returns the coins
        whose failed attempt turned out to exist at the exchange."""

        with PostgresUnitOfWork(self._factory) as uow:
            failed = recent_failed_dispatches(uow.connection, now=self._clock())
        return {ledger.identity["symbol"].upper() for ledger in failed if self._adopt_late_order(ledger)}

    def _adopt_late_order(self, ledger: TrancheLedger) -> bool:
        observation = self._observe(ledger)
        if observation.presence is not OrderPresence.FOUND:
            return False
        with PostgresUnitOfWork(self._factory) as uow:
            stored, submission = self._locked(uow.connection, ledger)
            step = late_order_found(stored.ledger, observation)
            if not step.events:
                return False
            if submission.lifecycle_state in _IN_FLIGHT:
                LifecycleSubmissionStore(uow.connection).mark_submitted(
                    submission_intent_id=submission.submission_intent_id,
                    exchange_order_id=observation.exchange_order_id,
                    exchange_status="ACCEPTED",
                )
            LifecycleTrancheStore(uow.connection).save(stored, step)
        _LOGGER.error("order exists although its submission was recorded as failed: %s", ledger.tranche_id)
        return True

    # Submission -----------------------------------------------------------

    def submit_ready(
        self,
        *,
        permission: Callable[[TrancheLedger], EntryPermission],
        refusal: Callable[[Any, TrancheLedger], str | None],
    ) -> PumpReport:
        """Create authorized entries, or end those that lost their permission.

        `refusal` names what forbids a create call right now, or returns None. It makes no network
        call and is asked again in the transaction that claims the call; a refused entry waits.
        """

        report = PumpReport()
        with PostgresUnitOfWork(self._factory) as uow:
            tranches = LifecycleTrancheStore(uow.connection).list_open()
        for ledger in tranches:
            submission = self._submission(ledger)
            if submission.lifecycle_state != _READY or ledger.cancel_request is not None:
                continue
            if ledger.identity["symbol"].upper() in report.problem_symbols:
                report.waiting.append(f"{ledger.tranche_id}:COIN_OUTCOME_UNKNOWN")
                continue
            answer = permission(ledger)
            if answer.decision is EntryDecision.END:
                self._fail_before_create(ledger, reason_code=answer.reason_code or "PERMISSION_REFUSED")
                continue
            if answer.decision is not EntryDecision.SEND:
                report.waiting.append(f"{ledger.tranche_id}:{answer.reason_code}")
                continue
            if self._entries_enabled and not self._creates_allowed():
                report.waiting.append(f"{ledger.tranche_id}:CREATES_NOT_ALLOWED")
                continue
            with PostgresUnitOfWork(self._factory) as uow:
                refused = refusal(uow.connection, ledger)
            if refused is not None:
                report.waiting.append(f"{ledger.tranche_id}:{refused}")
                continue
            if not self._entries_enabled:
                # The same venue-limit check as a real create, so "would have entered" never claims
                # more than a create would have had; then it is recorded and nothing is sent.
                if self._checked_order(ledger, report, requested_at=self._clock()) is not None:
                    self._fail_before_create(ledger, reason_code="CREATES_NOT_ENABLED")
                continue
            self._submit_one(ledger, report, refusal=refusal)
        return report

    def _checked_order(self, ledger: TrancheLedger, report: PumpReport, *, requested_at: datetime) -> Any:
        """The entry order when the venue limits allow it; otherwise the entry waits or ends here."""

        order = self._entry_order(ledger, requested_at=requested_at)
        try:
            facts = self._port.hard_facts(symbol=order.symbol)
        except Exception as exc:  # noqa: BLE001 - unreadable venue facts mean waiting, not a blocked loop.
            _LOGGER.warning("venue facts are not read for %s: %s", order.symbol, describe_failure(exc))
            facts = None
        if facts is None:
            report.waiting.append(f"{ledger.tranche_id}:VENUE_FACTS_UNAVAILABLE")
            return None
        violation = hard_fact_violation(order, facts)
        if violation is not None:
            self._fail_before_create(ledger, reason_code=violation)
            return None
        return order

    def _creates_allowed(self) -> bool:
        """Only the simulator may create orders without a certified exchange profile."""

        if isinstance(self._port, SimulatedExchange):
            return True
        return self._conformance is not None and self._conformance.exposure_changing_enabled

    def _submit_one(
        self, ledger: TrancheLedger, report: PumpReport, *, refusal: Callable[[Any, TrancheLedger], str | None]
    ) -> None:
        requested_at = self._clock()
        order = self._checked_order(ledger, report, requested_at=requested_at)
        if order is None:
            return
        cutpoint = self._claim(ledger, report, started=requested_at, refusal=refusal)
        if cutpoint is None:
            return
        report.created += 1
        try:
            result = self._port.submit_entry(order)
        except Exception as exc:  # noqa: BLE001 - after the cutpoint every failure is an unknown outcome.
            _LOGGER.error("create call outcome is unknown: %s %s", ledger.tranche_id, describe_failure(exc))
            result = SubmitResult(SubmitOutcome.AMBIGUOUS, reason_code=type(exc).__name__)
        self._record_result(ledger, cutpoint=cutpoint, result=result, report=report)

    def _claim(
        self,
        ledger: TrancheLedger,
        report: PumpReport,
        *,
        started: datetime,
        refusal: Callable[[Any, TrancheLedger], str | None],
    ) -> str | None:
        """Only the caller that moves READY to SUBMITTING may call create."""

        cutpoint = f"cutpoint-{uuid4().hex}"
        with PostgresUnitOfWork(self._factory) as uow:
            stored, submission = self._locked(uow.connection, ledger)
            if (
                stored.ledger.terminal
                or stored.ledger.cancel_request is not None
                or submission.lifecycle_state != _READY
            ):
                return None
            refused = refusal(uow.connection, ledger)
            if refused is not None:
                report.waiting.append(f"{ledger.tranche_id}:{refused}")
                return None
            LifecycleSubmissionStore(uow.connection).mark_submitting(
                submission_intent_id=submission.submission_intent_id,
                dispatch_cutpoint_id=cutpoint,
                started_at=_text_time(started),
            )
        return cutpoint

    def _record_result(
        self, ledger: TrancheLedger, *, cutpoint: str, result: SubmitResult, report: PumpReport
    ) -> None:
        ended_elsewhere = False
        with PostgresUnitOfWork(self._factory) as uow:
            stored, submission = self._locked(uow.connection, ledger)
            if stored.ledger.terminal or submission.lifecycle_state not in _IN_FLIGHT:
                ended_elsewhere = stored.ledger.state == "SUBMISSION_FAILED"
            elif result.outcome is SubmitOutcome.REJECTED:
                step = submission_failed(
                    stored.ledger,
                    reason_code=result.reason_code or "REJECTED",
                    at=self._clock(),
                    rejected=True,
                    cutpoint_id=cutpoint,
                )
                LifecycleTrancheStore(uow.connection).save(stored, step)
            elif result.outcome is SubmitOutcome.AMBIGUOUS:
                # Another process may have looked the attempt up and marked it already.
                if submission.lifecycle_state == "SUBMITTING":
                    LifecycleSubmissionStore(uow.connection).mark_uncertain(
                        submission_intent_id=submission.submission_intent_id,
                        dispatch_cutpoint_id=cutpoint,
                        uncertain_at=_text_time(self._clock()),
                        error_code=result.reason_code or "AMBIGUOUS",
                    )
                report.unresolved += 1
                report.problem_symbols.add(ledger.identity["symbol"].upper())
            # An accepted order is recorded by the observation that proves it.
        if result.outcome is not SubmitOutcome.ACCEPTED:
            return
        if not ended_elsewhere:
            self._record(ledger, self._observe(ledger), report)
        else:
            if not self._adopt_late_order(ledger):
                _LOGGER.error("accepted order of an ended submission is not visible yet: %s", ledger.tranche_id)
            # Found or not, an order that was counted as missing makes the account unknown.
            report.unresolved += 1
            report.problem_symbols.add(ledger.identity["symbol"].upper())

    def _fail_before_create(self, ledger: TrancheLedger, *, reason_code: str) -> None:
        with PostgresUnitOfWork(self._factory) as uow:
            stored, submission = self._locked(uow.connection, ledger)
            if (
                stored.ledger.terminal
                or submission.lifecycle_state != _READY
                or submission.dispatch_attempts != 0
            ):
                return
            step = submission_failed(stored.ledger, reason_code=reason_code, at=self._clock(), rejected=False)
            LifecycleTrancheStore(uow.connection).save(stored, step)

    # Shared ---------------------------------------------------------------

    def _locked(self, connection, ledger: TrancheLedger) -> tuple[StoredTranche, LifecycleSubmissionRecord]:
        """Lock order is always the ledger first, then the submission row."""

        stored = LifecycleTrancheStore(connection).get(tranche_id=ledger.tranche_id, for_update=True)
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT 1 FROM triggertrade_lifecycle_submission_intents
                WHERE target_client_order_id = %s FOR UPDATE
                """,
                (ledger.client_order_id,),
            )
        submission = LifecycleSubmissionStore(connection).get_by_target_client_order_id(
            target_client_order_id=ledger.client_order_id
        )
        if stored is None or submission is None:
            raise ExecutionIntegrityConflict("tranche ledger has no matching submission intent")
        return stored, submission

    def _submission(self, ledger: TrancheLedger) -> LifecycleSubmissionRecord:
        with PostgresUnitOfWork(self._factory) as uow:
            record = LifecycleSubmissionStore(uow.connection).get_by_target_client_order_id(
                target_client_order_id=ledger.client_order_id
            )
        if record is None:
            raise ExecutionIntegrityConflict("tranche ledger has no matching submission intent")
        return record

    def _entry_order(self, ledger: TrancheLedger, *, requested_at: datetime) -> EntryOrder:
        with PostgresUnitOfWork(self._factory) as uow:
            record = OrderSpecStore(uow.connection).get_by_order_spec_id(order_spec_id=ledger.identity["order_spec_id"])
        if record is None:
            raise ExecutionIntegrityConflict("tranche ledger has no order spec")
        return entry_order_from_spec(record.payload, client_order_id=ledger.client_order_id, requested_at=requested_at)


def entry_order_from_spec(payload: dict[str, Any], *, client_order_id: str, requested_at: datetime) -> EntryOrder:
    spec = payload["order_spec"]
    return EntryOrder(
        client_order_id=client_order_id,
        symbol=spec["symbol"],
        direction=spec["direction"],
        quantity=Decimal(spec["entry"]["quantity"]),
        price=Decimal(spec["entry"]["price"]),
        take_profit=Decimal(spec["take_profit"]["price"]),
        stop_loss=Decimal(spec["stop_loss"]["price"]),
        leverage=Decimal(str(spec["leverage"])),
        requested_at=requested_at,
    )


def hard_fact_violation(order: EntryOrder, facts: HardExecutionFacts) -> str | None:
    """Check the approved order against current venue limits without changing it."""

    if not facts.tradeable:
        return "INSTRUMENT_NOT_TRADEABLE"
    if any(price % facts.tick_size != 0 for price in (order.price, order.take_profit, order.stop_loss)):
        return "PRICE_PRECISION"
    if order.quantity % facts.qty_step != 0:
        return "QUANTITY_PRECISION"
    if order.quantity < facts.min_order_qty:
        return "BELOW_MIN_QUANTITY"
    if facts.max_order_qty is not None and order.quantity > facts.max_order_qty:
        return "ABOVE_MAX_QUANTITY"
    if order.quantity * order.price < facts.min_notional:
        return "BELOW_MIN_NOTIONAL"
    if order.leverage > facts.max_leverage:
        return "ABOVE_MAX_LEVERAGE"
    return None


def describe_failure(exc: BaseException) -> str:
    """Type and place only: the text of an exchange or database error may carry private data."""

    trace = exc.__traceback__
    while trace is not None and trace.tb_next is not None:
        trace = trace.tb_next
    if trace is None:
        return type(exc).__name__
    return f"{type(exc).__name__}@{Path(trace.tb_frame.f_code.co_filename).name}:{trace.tb_lineno}"


def _text_time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def recent_failed_dispatches(connection: Any, *, now: datetime) -> tuple[TrancheLedger, ...]:
    """Failed submissions that sent a create call within `FAILED_ATTEMPT_WINDOW`.

    The request timestamp of the attempt decides; an attempt without one stays included.
    """

    submissions = LifecycleSubmissionStore(connection)
    recent = []
    for ledger in LifecycleTrancheStore(connection).list_failed_dispatches():
        record = submissions.get_by_target_client_order_id(target_client_order_id=ledger.client_order_id)
        started = None if record is None else record.last_dispatch_started_at
        if started is None or now <= _parse(started) + FAILED_ATTEMPT_WINDOW:
            recent.append(ledger)
    return tuple(recent)


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


__all__ = [
    "EntryDecision",
    "EntryPermission",
    "ExecutionIntegrityConflict",
    "LifecycleExecutionPump",
    "PumpReport",
    "describe_failure",
    "entry_order_from_spec",
    "hard_fact_violation",
]
