"""Version-isolated v1.2.17 situation lookup around the canonical F-013 monitor.

F-013 remains the owner of frozen-predicate evaluation, delayed placement,
idempotent cancellation signals and terminal tombstones. This wrapper checks
that a monitor request belongs to a persisted v5 situation.
"""

from __future__ import annotations

from datetime import datetime

from triggertrade.contracts.v1217 import validate_market_handoff_v5
from triggertrade.set_engine.cancellation import (
    F013EvaluationRequest, F013EvaluationResult, F013PendingEntryMonitor,
    F013PredicateOutcome, _evaluate_conditions, _frozen_record_reason,
    _matching_terminal, _unavailable_reason, _validated_request,
)
from triggertrade.canonical_json import canonical_json_digest

from .durable_messages import DurableMessageStore
from .postgres import OwnerStateStore, PostgresPersistenceError


class SetV1217MonitorError(PostgresPersistenceError):
    pass


class SetV1217Monitor:
    def __init__(self, connection) -> None:
        self._state = OwnerStateStore(connection)
        self._monitor = F013PendingEntryMonitor(connection)
        self._messages = DurableMessageStore(connection)

    def handoff_if_current(self, *, set_result_id: str, as_of: str) -> dict | None:
        """Read-time expiry check; not an atomic Order Lifecycle admission gate."""

        handoff = self._handoff(set_result_id)
        if handoff is None:
            return None
        if self._state.get(owner="SET", state_type="SET_V1217_INVALIDATED", state_id=set_result_id) is not None:
            return None
        if self._state.get(owner="SET", state_type="SET_V1217_TERMINAL", state_id=set_result_id) is not None:
            return None
        body = handoff["market_handoff"]
        expiry = body["situation_validity"]["expires_at"]
        if expiry is not None and _timestamp(as_of) >= _timestamp(expiry):
            return None
        if _timestamp(as_of) < _timestamp(body["snapshot"]["matched_at"]):
            return None
        return handoff

    def evaluate_pending(self, request: F013EvaluationRequest) -> F013EvaluationResult:
        request = _validated_request(request)
        self._messages.lock_frontier_head(scope_key=f"V1217_SITUATION:{request.set_result_id}")
        handoff = self._handoff(request.set_result_id)
        if handoff is None:
            raise SetV1217MonitorError("v1.2.17 situation is absent")
        body = handoff["market_handoff"]
        if (
            body["decision_cycle_id"] != request.decision_cycle_id
            or body["set_result_id"] != request.set_result_id
            or body["symbol"] != request.symbol
            or body["situation_validity"]["frozen_condition_record_id"] != request.condition_record_id
        ):
            raise SetV1217MonitorError("F-013 request does not match v1.2.17 situation")
        if request.terminal is not None:
            terminal = _matching_terminal(request)
            if terminal is None:
                raise SetV1217MonitorError("terminal binding does not match situation")
            if self._state.get(owner="SET", state_type="SET_V1217_TERMINAL", state_id=request.set_result_id) is None:
                self._state.put_if_absent(
                    owner="SET", state_type="SET_V1217_TERMINAL", state_id=request.set_result_id,
                    payload={"set_v1217_terminal": {
                        "set_result_id": request.set_result_id,
                        "decision_cycle_id": request.decision_cycle_id,
                        "source_event_id": request.source_event_id,
                        "terminal_event_type": terminal.event_type,
                    }},
                )
        elif request.placement is None and request.observations:
            self._record_preplacement_validity(request, matched_at=body["snapshot"]["matched_at"])
        # F-013 performs the existing predicate, placement, cancellation and
        # terminal transitions. The caller supplies only governed observations.
        result = self._monitor.evaluate(request)
        if result.pending_validity.value in {"INVALID", "UNAVAILABLE"} and result.signal_id is not None:
            payload = {"set_v1217_invalidation": {
                "set_result_id": request.set_result_id,
                "decision_cycle_id": request.decision_cycle_id,
                "signal_id": result.signal_id,
                "signal_digest": canonical_json_digest(result.signal_payload),
            }}
            existing = self._state.get(owner="SET", state_type="SET_V1217_INVALIDATED", state_id=request.set_result_id)
            if existing is None:
                self._state.put_if_absent(
                    owner="SET", state_type="SET_V1217_INVALIDATED",
                    state_id=request.set_result_id, payload=payload,
                )
        return result

    def _record_preplacement_validity(self, request: F013EvaluationRequest, *, matched_at: str) -> None:
        if self._state.get(owner="SET", state_type="SET_V1217_TERMINAL", state_id=request.set_result_id) is not None:
            return
        if _timestamp(request.evaluated_at) < _timestamp(matched_at):
            raise SetV1217MonitorError("pre-placement observation precedes situation match")
        for observation in request.observations:
            if observation.evidence_effective_at is not None and _timestamp(observation.evidence_effective_at) > _timestamp(request.evaluated_at):
                raise SetV1217MonitorError("pre-placement evidence is not yet effective")
        frozen = self._monitor._load_frozen_condition(request.condition_record_id)
        problem = _frozen_record_reason(request, frozen)
        evaluations = _evaluate_conditions(frozen, request.observations) if problem is None else ()
        invalid = next((item for item in evaluations if item.outcome is F013PredicateOutcome.TRUE), None)
        unavailable = problem or _unavailable_reason(evaluations)
        if invalid is not None or unavailable is not None:
            payload = {"set_v1217_invalidation": {
                "set_result_id": request.set_result_id,
                "decision_cycle_id": request.decision_cycle_id,
                "source_event_id": request.source_event_id,
                "evaluated_at": request.evaluated_at,
                "status": "INVALID" if invalid is not None else "UNAVAILABLE",
                "reason_code": invalid.condition.condition_id if invalid is not None else unavailable.value,
            }}
            existing = self._state.get(owner="SET", state_type="SET_V1217_INVALIDATED", state_id=request.set_result_id)
            if existing is None:
                self._state.put_if_absent(
                    owner="SET", state_type="SET_V1217_INVALIDATED",
                    state_id=request.set_result_id, payload=payload,
                )
            return
        if self._state.get(owner="SET", state_type="SET_V1217_INVALIDATED", state_id=request.set_result_id) is not None:
            return
        payload = {"set_v1217_validity": {
            "set_result_id": request.set_result_id,
            "decision_cycle_id": request.decision_cycle_id,
            "source_event_id": request.source_event_id,
            "evaluated_at": request.evaluated_at,
            "status": "VALID",
        }}
        existing = self._state.get(owner="SET", state_type="SET_V1217_PRE_ADMISSION_VALIDITY", state_id=request.set_result_id)
        if existing is None:
            self._state.put_if_absent(
                owner="SET", state_type="SET_V1217_PRE_ADMISSION_VALIDITY",
                state_id=request.set_result_id, payload=payload,
            )
        elif _timestamp(existing.payload["set_v1217_validity"]["evaluated_at"]) < _timestamp(request.evaluated_at):
            self._state.compare_and_set(
                owner="SET", state_type="SET_V1217_PRE_ADMISSION_VALIDITY",
                state_id=request.set_result_id, expected_revision=existing.revision,
                payload=payload,
            )
        elif existing.payload["set_v1217_validity"]["source_event_id"] != request.source_event_id:
            raise SetV1217MonitorError("pre-placement observation conflicts at the same or older timestamp")

    def _handoff(self, set_result_id: str) -> dict | None:
        record = self._state.get(owner="SET", state_type="SET_V1217_SITUATION", state_id=set_result_id)
        if record is None:
            return None
        try:
            return validate_market_handoff_v5(record.payload["set_v1217_situation"]["handoff"])
        except (KeyError, ValueError) as exc:
            raise SetV1217MonitorError("persisted v1.2.17 situation is invalid") from exc


def _timestamp(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError) as exc:
        raise SetV1217MonitorError("invalid situation observation time") from exc
    if parsed.tzinfo is None:
        raise SetV1217MonitorError("situation observation time lacks timezone")
    return parsed
