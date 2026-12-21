"""Owner handlers that connect Portfolio, Set, Position and Order Lifecycle.

Each handler runs inside the transaction of one durable message. The next
message is written by the owner stores in that same transaction.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import logging
from typing import Any

from triggertrade.canonical_json import canonical_json_digest
from triggertrade.lifecycle_tranche_ledger import IDENTITY_FIELDS, TrancheLedger, request_cancel
from triggertrade.persistence.coins_scope_store import CoinsScopeStore
from triggertrade.persistence.durable_messages import OutboxMessageRecord
from triggertrade.persistence.lifecycle_start_gate_store import LifecycleStartGateStore
from triggertrade.persistence.lifecycle_submission_store import LifecycleSubmissionStore
from triggertrade.persistence.lifecycle_tranche_store import LifecycleTrancheStore
from triggertrade.persistence.order_spec_store import OrderSpecStore
from triggertrade.persistence.portfolio_current_booking_workflow import PortfolioCurrentBookingWorkflow
from triggertrade.persistence.portfolio_grant_decision_store import PortfolioGrantDecisionStore
from triggertrade.persistence.position_construction_workflow import PositionConstructionWorkflow
from triggertrade.persistence.position_opportunity_store import PositionOpportunityStore
from triggertrade.persistence.postgres import OwnerStateStore, PostgresPersistenceError
from triggertrade.position_rules.construction import PositionConstructionCommand
from triggertrade.position_rules.handler import PositionOpportunityCommand
from triggertrade.services.canonical_portfolio import CanonicalPortfolio
from triggertrade.services.canonical_situation import Situation
from triggertrade.services.owner_dispatch import CanonicalChainFactory
from triggertrade.set_engine.cancellation import (
    F013EvaluationRequest,
    F013OrderPlacedBinding,
    F013PendingEntryMonitor,
    F013PendingValidity,
    F013PredicateObservation,
    F013PredicateStatus,
    F013TerminalBinding,
)
from triggertrade.set_engine.handler import SetDurableHandler, set_identities
from triggertrade.set_engine.rearm import SetRearmStore
from triggertrade.set_scope import SetConfigurationBinding, SetFormationEpoch
from triggertrade.rules.trading import DirectionMode, TradingRulesVersion


_LOGGER = logging.getLogger(__name__)


class CanonicalChainConflict(PostgresPersistenceError):
    """Raised when a message refers to facts that its owner never recorded."""


_CUTOFF = timedelta(minutes=5)
_ENTRY_CHECK = "SET_ENTRY_CHECK"
_ENTRY_CHECK_RESULT = "SET_ENTRY_CHECK_RESULT"
_ENTRY_CHECK_DEFERRAL = "SET_ENTRY_CHECK_DEFERRAL"
# Two deferred cutoffs in a row end an entry that was not sent (v1.2.20 section 4.1.4).
_MAX_DEFERRED = 2
# An open cutoff of a placed order is given up after this long, without any cancel (section 4.2.2).
_OPEN_CUTOFF_LIMIT = timedelta(days=1)


@dataclass(frozen=True)
class EntryCheck:
    """Set's answer about an entry that was not sent yet."""

    validity: F013PendingValidity
    # The oldest cutoff that still has to be evaluated; None when the answer is final for now.
    next_cutoff: datetime | None = None
    condition_ids: tuple[str, ...] = ()
    # Cutoffs in a row whose data was missing (v1.2.20 section 4.1); nothing is sent while above zero.
    deferred: int = 0


@dataclass(frozen=True)
class ChainConfiguration:
    portfolio_id: str
    rules: TradingRulesVersion
    set_binding: SetConfigurationBinding
    # Venue facts of one symbol in the form expected by the grant; None when unavailable.
    venue_facts: Callable[[str], dict[str, Any] | None]
    clock: Callable[[], datetime]
    # Coins the owner allows right now; None when the settings cannot be read. Everything else in
    # `rules` stays fixed while the process runs, so a started cycle keeps its limits.
    enabled_coins: Callable[[], frozenset[str] | None]
    # Writes one system message for the owner (keyword arguments dedupe_key, title, body). It is
    # called after the stop it reports is committed; a failure is logged and retried by the loop.
    notify: Callable[..., None] = field(default=lambda **_: None)

    def __post_init__(self) -> None:
        # Set decides the direction, so a rules version that forbids one side cannot be honoured here.
        if self.rules.draft.direction_mode is not DirectionMode.LONG_SHORT:
            raise ValueError("the canonical chain supports only trading rules with both directions")

    def portfolio(self, connection) -> CanonicalPortfolio:
        return CanonicalPortfolio(
            connection, portfolio_id=self.portfolio_id, rules=self.rules, enabled_coins=self.enabled_coins
        )

    @property
    def set_key(self) -> dict[str, str]:
        return {"set_id": self.set_binding.set_config_id, "set_version": self.set_binding.set_config_version}


def canonical_chain_factory(configuration: ChainConfiguration) -> CanonicalChainFactory:
    return lambda connection: CanonicalChain(connection, configuration)


class CanonicalChain:
    """Message handlers of one transaction."""

    def __init__(self, connection, configuration: ChainConfiguration) -> None:
        self._connection = connection
        self._config = configuration
        self._now = _text_time(configuration.clock())
        self._portfolio = configuration.portfolio(connection)
        self._routes: dict[tuple[str, str, str, str], Callable[[dict[str, Any]], str]] = {
            ("Portfolio", "Set", "COINS", "2"): self._coins,
            ("Set", "Position", "MARKET_HANDOFF", "4"): self._market_handoff,
            ("Position", "Portfolio", "APPROVE_REJECT", "5"): self._position_answer,
            ("Portfolio", "Position", "CAPITAL_AND_LIMITS", "5"): self._capital_grant,
            ("Position", "Lifecycle", "ORDER_SPEC", "5"): self._order_spec,
            ("Portfolio", "Lifecycle", "SUBMIT_AUTHORIZED", "5"): self._submit_authorized,
            ("Lifecycle", "Portfolio", "ORDER_EVENT", "7"): self._order_event,
            ("Order Lifecycle", "Set", "ORDER_PLACED", "3"): self._order_placed,
            ("Set", "Order Lifecycle", "ORDER_CANCEL_SIGNAL", "2"): self._order_cancel_signal,
        }

    def handles(self, route: tuple[str, str, str, str]) -> bool:
        return route in self._routes

    def handle(self, message: OutboxMessageRecord) -> str:
        route = (message.producer, message.consumer, message.message_type, message.message_version)
        return self._routes[route](message.payload)

    # Set ------------------------------------------------------------------

    def _coins(self, payload: dict[str, Any]) -> str:
        result = CoinsScopeStore(self._connection).apply_to_set(
            payload, configuration_binding=self._config.set_binding
        )
        return f"coins_applied:{len(result.applied)}"

    def _order_placed(self, payload: dict[str, Any]) -> str:
        if "entry_lifecycle_event" not in payload:
            F013OrderPlacedBinding.from_payload(payload)
            return "order_placed_recorded"
        terminal = F013TerminalBinding.from_payload(payload)
        F013PendingEntryMonitor(self._connection).evaluate(
            F013EvaluationRequest(
                decision_cycle_id=terminal.decision_cycle_id,
                set_result_id=terminal.set_result_id,
                tranche_id=terminal.tranche_id,
                symbol=terminal.symbol,
                condition_record_id=self._condition_record_id(terminal.set_result_id),
                evaluated_at=terminal.occurred_at,
                source_event_id=payload["entry_lifecycle_event"]["event_id"],
                placement=None,
                terminal=terminal,
            )
        )
        return "pending_monitor_stopped"

    def _condition_record_id(self, set_result_id: str) -> str:
        return set_identities(self._epoch_of(set_result_id))["condition_record_id"]

    def _epoch_of(self, set_result_id: str) -> SetFormationEpoch:
        record = OwnerStateStore(self._connection).get(owner="SET", state_type="SET_RESULT", state_id=set_result_id)
        if record is None:
            raise CanonicalChainConflict("set result does not exist")
        body = record.payload["set_result"]
        epoch = CoinsScopeStore(self._connection).get_formation_epoch(
            symbol=body["symbol"], formation_epoch=body["formation_epoch"]
        )
        if epoch is None:
            raise CanonicalChainConflict("set result has no formation epoch")
        return epoch

    # Position -------------------------------------------------------------

    def _market_handoff(self, payload: dict[str, Any]) -> str:
        body = payload["market_handoff"]
        cycle = body["decision_cycle_id"]
        record, _ = PositionOpportunityStore(self._connection).evaluate_and_record(
            PositionOpportunityCommand(
                event_id=_id("position-event", cycle),
                position_decision_id=_id("position-decision", cycle),
                occurred_at=body["created_at"],
                market_handoff=payload,
                rules_version=self._config.rules,
            )
        )
        return f"position_decision:{record.decision}"

    def _capital_grant(self, payload: dict[str, Any]) -> str:
        grant = payload["capital_and_limits"]
        opportunity = PositionOpportunityStore(self._connection).get_by_position_decision_id(
            position_decision_id=grant["position_decision_id"]
        )
        if opportunity is None:
            raise CanonicalChainConflict("capital grant has no position decision")
        cycle = grant["decision_cycle_id"]
        record, _ = PositionConstructionWorkflow(self._connection).evaluate_and_record(
            PositionConstructionCommand(
                event_id=_id("construction-event", cycle),
                occurred_at=self._now,
                construction_result_id=_id("construction-result", cycle),
                position_plan_id=_id("position-plan", cycle),
                tranche_id=_id("tranche", cycle),
                order_spec_id=_id("order-spec", cycle),
                capital_grant=payload,
                position_opportunity_state=opportunity.payload,
            )
        )
        return f"construction:{record.status}"

    # Portfolio ------------------------------------------------------------

    def _position_answer(self, payload: dict[str, Any]) -> str:
        if "position_decision" in payload:
            detail = self._decision(payload)
        else:
            detail = self._construction(payload["position_construction_result"])
        self._portfolio.publish_coins(at=self._now)
        return detail

    def _decision(self, payload: dict[str, Any]) -> str:
        body = payload["position_decision"]
        symbol, cycle = body["symbol"], body["decision_cycle_id"]
        epoch = self._epoch_of(body["set_result_id"])
        # Portfolio state is the first Portfolio row taken by every step.
        state = self._portfolio.state()
        self._portfolio.cycle_started(symbol=symbol, scope_revision=epoch.formation_epoch, decision_cycle_id=cycle)
        if body["decision"] != "APPROVE":
            self._portfolio.cycle_done(symbol=symbol, decision_cycle_id=cycle)
            return "position_rejected"
        policy = self._portfolio.grant_policy(symbol=symbol, at=self._now)
        venue_facts = self._config.venue_facts(symbol)
        if policy is None or venue_facts is None:
            self._portfolio.cycle_done(symbol=symbol, decision_cycle_id=cycle)
            _LOGGER.warning("grant refused for %s: limits or venue facts are unavailable", symbol)
            return "grant_refused:FACTS_UNAVAILABLE"
        record, _ = PortfolioGrantDecisionStore(self._connection).evaluate_and_record(
            grant_decision_id=_id("grant-decision", cycle),
            capital_grant_id=_id("capital-grant", cycle),
            approved_decision=payload,
            portfolio_state=state,
            policy=policy,
            venue_facts=venue_facts,
            as_of=self._now,
        )
        if record.capital_grant is None:
            self._portfolio.cycle_done(symbol=symbol, decision_cycle_id=cycle)
            return f"grant_refused:{record.primary_reason}"
        return "capital_granted"

    def _construction(self, body: Mapping[str, Any]) -> str:
        symbol, cycle = body["symbol"], body["decision_cycle_id"]
        state = self._portfolio.state()
        # Booked or refused, this cycle no longer holds back a new OPEN.
        self._portfolio.cycle_done(symbol=symbol, decision_cycle_id=cycle)
        if body["outcome"] != "CONSTRUCTED":
            return "construction_rejected"
        policy = self._portfolio.booking_policy(symbol=symbol, at=self._now)
        if policy is None:
            return "booking_refused:FACTS_UNAVAILABLE"
        booking, _ = PortfolioCurrentBookingWorkflow(self._connection).evaluate_and_record(
            booking_id=_id("booking", cycle),
            authorization_id=_id("authorization", cycle),
            construction_result_id=body["construction_result_id"],
            portfolio_state=state,
            policy=policy,
            authorized_at=self._now,
        )
        if booking.authorization is None:
            return f"booking_refused:{booking.primary_reason}"
        spec = OrderSpecStore(self._connection).get_by_construction_result_id(
            construction_result_id=body["construction_result_id"]
        )
        self._portfolio.hold(authorization=booking.authorization.payload, order_spec=spec.payload, at=self._now)
        return "submission_authorized"

    def _order_event(self, payload: dict[str, Any]) -> str:
        applied = self._portfolio.apply_order_event(payload, delivered_at=self._now)
        self._portfolio.publish_coins(at=self._now)
        return f"order_event_{'applied' if applied else 'not_newer'}:{payload['order_event']['event_type']}"

    # Order Lifecycle ------------------------------------------------------

    def _order_spec(self, payload: dict[str, Any]) -> str:
        spec_id = payload["order_spec"]["order_spec_id"]
        if OrderSpecStore(self._connection).get_by_order_spec_id(order_spec_id=spec_id) is None:
            raise CanonicalChainConflict("order spec was not recorded by Position")
        return "order_spec_waits_for_authorization"

    def _submit_authorized(self, payload: dict[str, Any]) -> str:
        body = payload["submit_authorized"]
        spec = OrderSpecStore(self._connection).get_by_order_spec_id(order_spec_id=body["order_spec_id"])
        if spec is None:
            raise CanonicalChainConflict("authorization has no order spec")
        digest = sha256(f"{body['order_spec_id']}\x1f{body['authorization_id']}".encode()).hexdigest()
        gate, _ = LifecycleStartGateStore(self._connection).accept(
            start_gate_id=f"start-gate-{digest[:32]}", order_spec=spec.payload, submit_authorized=payload
        )
        submission, _ = LifecycleSubmissionStore(self._connection).prepare(
            submission_intent_id=_id("submission", body["decision_cycle_id"]), start_gate=gate
        )
        entry = spec.payload["order_spec"]
        LifecycleTrancheStore(self._connection).create(
            TrancheLedger(
                identity={name: getattr(submission, name) for name in IDENTITY_FIELDS},
                client_order_id=submission.target_client_order_id,
                direction=entry["direction"],
                quantity=Decimal(entry["entry"]["quantity"]),
            )
        )
        return "ready_to_submit"

    def _order_cancel_signal(self, payload: dict[str, Any]) -> str:
        body = payload["order_cancel_signal"]
        tranches = LifecycleTrancheStore(self._connection)
        stored = tranches.get(tranche_id=body["tranche_id"], for_update=True)
        if stored is None or stored.ledger.identity["decision_cycle_id"] != body["decision_cycle_id"]:
            raise CanonicalChainConflict("cancel signal has no matching tranche")
        step = request_cancel(
            stored.ledger,
            request_id=body["signal_id"],
            cause=body["cause"],
            at=self._config.clock(),
        )
        tranches.save(stored, step)
        return "entry_cancel_requested" if step.ledger != stored.ledger else "entry_already_ended"

    # Steps started by the loop, not by a message ---------------------------

    def needs_evaluation(self, *, symbol: str) -> bool:
        """True when the coin may form a match or has a used situation that may reset."""

        if not SetRearmStore(self._connection).get(**self._config.set_key, symbol=symbol).armed:
            return True
        return self._free_epoch(symbol) is not None

    def apply_situation(self, situation: Situation) -> str:
        """Re-arm or publish one match. Runs under the lock of the active epoch."""

        epoch = self._free_epoch(situation.symbol, for_update=True)
        rearm = SetRearmStore(self._connection)
        key = {**self._config.set_key, "symbol": situation.symbol}
        before = rearm.get(**key)
        after = rearm.observe_reset(
            **key,
            cutoff=situation.cutoff,
            formation_predicate=situation.formation_predicate,
            evidence_digest=situation.evidence_digest,
        )
        if after.armed and not before.armed:
            return "situation_reset"
        if situation.request is None:
            return "no_match"
        if epoch is None or situation.cutoff < _parse(epoch.opened_at):
            return "coin_not_open"
        if not rearm.may_match(**key, cutoff=situation.cutoff):
            return "situation_already_used"
        result = SetDurableHandler(self._connection).resolve(situation.request_for(epoch))
        if result.decision_cycle_id is None:
            raise CanonicalChainConflict("a matched situation was resolved without a decision cycle")
        rearm.consume(**key, cutoff=situation.cutoff, decision_cycle_id=result.decision_cycle_id)
        OwnerStateStore(self._connection).put_if_absent(
            owner="SET",
            state_type=_ENTRY_CHECK,
            state_id=result.decision_cycle_id,
            payload=_entry_check_payload(situation.cutoff, validity=F013PendingValidity.VALID, reason_code=None),
        )
        return "matched"

    def _free_epoch(self, symbol: str, *, for_update: bool = False) -> SetFormationEpoch | None:
        """The active OPEN of the coin, unless it already produced its one result."""

        epoch = CoinsScopeStore(self._connection).get_active_formation_epoch(symbol=symbol, for_update=for_update)
        if epoch is None:
            return None
        result = OwnerStateStore(self._connection).get(
            owner="SET", state_type="SET_RESULT", state_id=set_identities(epoch)["set_result_id"]
        )
        return epoch if result is None else None

    def entry_check(self, ledger: TrancheLedger, *, latest: datetime) -> EntryCheck:
        """Do the frozen conditions of this cycle still hold? Missed cutoffs are not skipped.

        A negative answer is stored for good, so it stays the same after a restart.
        """

        record = self._entry_check(ledger)
        try:
            body = record.payload["set_entry_check"]
            validity, cutoff = F013PendingValidity(body["validity"]), _parse(body["next_cutoff"])
            deferred = int(body.get("deferred", 0))
            readable = body["state_version"] == 1 and deferred >= 0
        except (AttributeError, KeyError, TypeError, ValueError):
            readable = False
        if not readable:
            return EntryCheck(F013PendingValidity.UNAVAILABLE)
        if validity is not F013PendingValidity.VALID or cutoff > latest:
            return EntryCheck(validity, deferred=deferred if validity is F013PendingValidity.VALID else 0)
        return EntryCheck(
            validity,
            next_cutoff=cutoff,
            condition_ids=self._condition_ids(ledger.identity["set_result_id"]),
            deferred=deferred,
        )

    def defer_entry_check(self, ledger: TrancheLedger, *, cutoff: datetime) -> bool:
        """The data of this cutoff stayed missing: go on with the next one (v1.2.20 section 4.1).

        The second deferral in a row is evaluated with the data marked unavailable, so it ends the
        entry on the same path as any other unavailable check. False when another process already
        handled this cutoff, or the entry is no longer waiting.
        """

        stored = LifecycleTrancheStore(self._connection).get(tranche_id=ledger.tranche_id, for_update=True)
        record = self._entry_check(ledger)
        if (
            stored is None
            or stored.ledger.state != "READY_TO_SUBMIT"
            or record is None
            or record.payload["set_entry_check"]["validity"] != F013PendingValidity.VALID.value
            or _parse(record.payload["set_entry_check"]["next_cutoff"]) != cutoff
        ):
            return False
        deferred = int(record.payload["set_entry_check"].get("deferred", 0)) + 1
        if deferred >= _MAX_DEFERRED:
            condition_ids = self._condition_ids(ledger.identity["set_result_id"])
            missing = tuple(
                F013PredicateObservation(
                    condition_id=item,
                    status=F013PredicateStatus.UNAVAILABLE,
                    observed_value=None,
                    evidence_digest=None,
                    evidence_effective_at=None,
                )
                for item in condition_ids
            )
            return self.record_entry_check(ledger, cutoff=cutoff, observations=missing)
        identity = ledger.identity
        store = OwnerStateStore(self._connection)
        store.put_if_absent(
            owner="SET",
            state_type=_ENTRY_CHECK_DEFERRAL,
            state_id=f"{identity['decision_cycle_id']}:{_text_time(cutoff)}",
            payload={
                "set_entry_check_deferral": {
                    "state_version": 1,
                    "decision_cycle_id": identity["decision_cycle_id"],
                    "tranche_id": ledger.tranche_id,
                    "cutoff": _text_time(cutoff),
                    "reason_code": "MARKET_DATA_MISSING",
                    "deferred_in_a_row": deferred,
                }
            },
        )
        store.compare_and_set(
            owner="SET",
            state_type=_ENTRY_CHECK,
            state_id=identity["decision_cycle_id"],
            expected_revision=record.revision,
            payload=_entry_check_payload(
                cutoff + _CUTOFF, validity=F013PendingValidity.VALID, reason_code=None, deferred=deferred
            ),
        )
        return True

    def record_entry_check(
        self, ledger: TrancheLedger, *, cutoff: datetime, observations: tuple[F013PredicateObservation, ...]
    ) -> bool:
        """Evaluate one cutoff; False when another process already did, or the entry is no longer waiting."""

        stored = LifecycleTrancheStore(self._connection).get(tranche_id=ledger.tranche_id, for_update=True)
        record = self._entry_check(ledger)
        if (
            stored is None
            or stored.ledger.state != "READY_TO_SUBMIT"
            or record is None
            # A negative answer is final.
            or record.payload["set_entry_check"]["validity"] != F013PendingValidity.VALID.value
            or _parse(record.payload["set_entry_check"]["next_cutoff"]) != cutoff
        ):
            return False
        identity = ledger.identity
        check = F013PendingEntryMonitor(self._connection).check_before_submission(
            F013EvaluationRequest(
                decision_cycle_id=identity["decision_cycle_id"],
                set_result_id=identity["set_result_id"],
                tranche_id=ledger.tranche_id,
                symbol=identity["symbol"],
                condition_record_id=self._condition_record_id(identity["set_result_id"]),
                evaluated_at=_text_time(cutoff),
                source_event_id=f"entry-check:{ledger.tranche_id}:{_text_time(cutoff)}",
                placement=None,
                observations=observations,
            )
        )
        store = OwnerStateStore(self._connection)
        store.put_if_absent(
            owner="SET",
            state_type=_ENTRY_CHECK_RESULT,
            state_id=f"{identity['decision_cycle_id']}:{_text_time(cutoff)}",
            payload={
                "set_entry_check_result": {
                    "state_version": 1,
                    "decision_cycle_id": identity["decision_cycle_id"],
                    "tranche_id": ledger.tranche_id,
                    "cutoff": _text_time(cutoff),
                    "validity": check.pending_validity.value,
                    "reason_code": check.reason_code,
                    "frozen_record_digest": check.frozen_record_digest,
                    "evaluations": list(check.evaluations),
                }
            },
        )
        store.compare_and_set(
            owner="SET",
            state_type=_ENTRY_CHECK,
            state_id=identity["decision_cycle_id"],
            expected_revision=record.revision,
            payload=_entry_check_payload(
                cutoff + _CUTOFF, validity=check.pending_validity, reason_code=check.reason_code
            ),
        )
        return True

    def _entry_check(self, ledger: TrancheLedger):
        return OwnerStateStore(self._connection).get(
            owner="SET", state_type=_ENTRY_CHECK, state_id=ledger.identity["decision_cycle_id"]
        )

    def next_pending_cutoff(self, *, placed: dict[str, Any], latest: datetime) -> datetime | None:
        """The oldest unchecked cutoff: a check missed during downtime is made up, not skipped.

        The newest cutoff may be checked ahead of them, see `monitor_pending_entry`. After the
        condition was found invalid there is nothing left to check: that signal stays the only one of its kind.
        """

        placement = F013OrderPlacedBinding.from_payload(placed)
        record = self._pending_check(placement.tranche_id)
        if record is None:
            return min(_floor(_parse(placement.order_placed_at)), latest)
        if record.payload["set_pending_check"]["invalid"]:
            return None
        following = _parse(record.payload["set_pending_check"]["checked_through"]) + _CUTOFF
        return following if following <= latest else None

    def _pending_check(self, tranche_id: str):
        return OwnerStateStore(self._connection).get(
            owner="SET", state_type="SET_PENDING_CHECK", state_id=tranche_id
        )

    def pending_condition_ids(self, *, placed: dict[str, Any]) -> tuple[str, ...]:
        return self._condition_ids(placed["order_placed"]["set_result_id"])

    def _condition_ids(self, set_result_id: str) -> tuple[str, ...]:
        frozen = OwnerStateStore(self._connection).get(
            owner="SET",
            state_type="SET_FROZEN_CONDITION",
            state_id=self._condition_record_id(set_result_id),
        )
        if frozen is None:
            return ()
        conditions = frozen.payload["set_frozen_condition"]["source_condition"]["conditions"]
        return tuple(item["condition_id"] for item in conditions)

    def monitor_pending_entry(
        self,
        *,
        placed: dict[str, Any],
        cutoff: datetime,
        observations: tuple[F013PredicateObservation, ...],
        ahead: bool = False,
    ) -> str:
        """`ahead` marks a check before older ones are made up, so they stay recorded as missing."""

        placement = F013OrderPlacedBinding.from_payload(placed)
        # A repeated check after a restart may see other facts, so they are part of its identity.
        digest = canonical_json_digest([item.to_payload() for item in observations])
        result = F013PendingEntryMonitor(self._connection).evaluate(
            F013EvaluationRequest(
                decision_cycle_id=placement.decision_cycle_id,
                set_result_id=placement.set_result_id,
                tranche_id=placement.tranche_id,
                symbol=placement.symbol,
                condition_record_id=self._condition_record_id(placement.set_result_id),
                evaluated_at=_text_time(cutoff),
                source_event_id=f"pending-check:{placement.tranche_id}:{_text_time(cutoff)}:{digest[:16]}",
                placement=placement,
                observations=observations,
            )
        )
        invalid = result.pending_validity is F013PendingValidity.INVALID
        if invalid or not ahead:
            self._record_pending_check(placement.tranche_id, cutoff=cutoff, invalid=invalid)
        return result.pending_validity.value

    def _record_pending_check(
        self, tranche_id: str, *, cutoff: datetime, invalid: bool, open_cutoffs: tuple[str, ...] | None = None
    ) -> None:
        store, record = OwnerStateStore(self._connection), self._pending_check(tranche_id)
        key = {"owner": "SET", "state_type": "SET_PENDING_CHECK", "state_id": tranche_id}
        known = () if record is None else tuple(record.payload["set_pending_check"].get("open_cutoffs", ()))
        body = {"state_version": 1, "checked_through": _text_time(cutoff), "invalid": invalid}
        kept = known if open_cutoffs is None else open_cutoffs
        if kept:
            # Cutoffs whose data was missing; checked when it arrives (v1.2.20 section 4.2).
            body["open_cutoffs"] = list(kept)
        payload = {"set_pending_check": body}
        if record is None:
            store.put_if_absent(**key, payload=payload)
            return
        current = record.payload["set_pending_check"]
        if invalid or cutoff > _parse(current["checked_through"]) or kept != known:
            if not invalid and cutoff < _parse(current["checked_through"]):
                body["checked_through"] = current["checked_through"]
            store.compare_and_set(**key, expected_revision=record.revision, payload=payload)

    def open_pending_cutoffs(self, *, placed: dict[str, Any]) -> tuple[datetime, ...]:
        record = self._pending_check(F013OrderPlacedBinding.from_payload(placed).tranche_id)
        if record is None or record.payload["set_pending_check"]["invalid"]:
            # After an INVALID check nothing is left to check.
            return ()
        return tuple(_parse(item) for item in record.payload["set_pending_check"].get("open_cutoffs", ()))

    def defer_pending_cutoff(self, *, placed: dict[str, Any], cutoff: datetime, latest: datetime) -> bool:
        """The data of this cutoff stayed missing: move on and keep it open (v1.2.20 section 4.2).

        Missing data never cancels a placed order. True when the cutoff before it is open too, so
        that the monitor has checked nothing for two cutoffs in a row.
        """

        placement = F013OrderPlacedBinding.from_payload(placed)
        open_cutoffs = {item for item in self.open_pending_cutoffs(placed=placed)}
        open_cutoffs.add(cutoff)
        dropped = {item for item in open_cutoffs if item < latest - _OPEN_CUTOFF_LIMIT}
        for item in sorted(dropped):
            _LOGGER.warning("pending check gave up a cutoff without data: %s %s", placement.tranche_id, _text_time(item))
        open_cutoffs -= dropped
        self._record_pending_check(
            placement.tranche_id,
            cutoff=cutoff,
            invalid=False,
            open_cutoffs=tuple(_text_time(item) for item in sorted(open_cutoffs)),
        )
        return cutoff - _CUTOFF in open_cutoffs

    def close_pending_cutoff(self, *, placed: dict[str, Any], cutoff: datetime) -> None:
        placement = F013OrderPlacedBinding.from_payload(placed)
        record = self._pending_check(placement.tranche_id)
        if record is None:
            return
        body = record.payload["set_pending_check"]
        remaining = tuple(item for item in body.get("open_cutoffs", ()) if _parse(item) != cutoff)
        self._record_pending_check(
            placement.tranche_id,
            cutoff=_parse(body["checked_through"]),
            invalid=bool(body["invalid"]),
            open_cutoffs=remaining,
        )


def _entry_check_payload(
    next_cutoff: datetime, *, validity: F013PendingValidity, reason_code: str | None, deferred: int = 0
) -> dict[str, Any]:
    body = {
        "state_version": 1,
        "next_cutoff": _text_time(next_cutoff),
        "validity": validity.value,
        "reason_code": reason_code,
    }
    if deferred:
        # A checked cutoff resets the count; a record without the field has none.
        body["deferred"] = deferred
    return {"set_entry_check": body}


def _id(prefix: str, decision_cycle_id: str) -> str:
    """Every identity of a cycle follows from the cycle, so a replay repeats it."""

    return f"{prefix}-{sha256(f'{prefix}:{decision_cycle_id}'.encode()).hexdigest()[:32]}"


def _floor(value: datetime) -> datetime:
    value = value.astimezone(UTC)
    return value - (value - datetime(1970, 1, 1, tzinfo=UTC)) % _CUTOFF


def _text_time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


__all__ = ["CanonicalChain", "CanonicalChainConflict", "ChainConfiguration", "EntryCheck", "canonical_chain_factory"]
