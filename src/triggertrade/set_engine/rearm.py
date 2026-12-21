"""One market situation produces one decision cycle (methodology v1.2.18 section 3)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from triggertrade.persistence.postgres import OwnerStateRecord, OwnerStateStore, PostgresPersistenceError
from triggertrade.set_engine.formulas import TriggerResult


_OWNER = "SET"
_STATE_TYPE = "SET_REARM_STATE"


class SetRearmConflict(PostgresPersistenceError):
    """Raised when a situation would be consumed twice."""


@dataclass(frozen=True)
class SetRearmState:
    armed: bool
    consumed_cutoff: datetime | None
    decision_cycle_id: str | None
    reset_cutoff: datetime | None


class SetRearmStore:
    """Durable consumed/armed state per Set version and symbol.

    The key holds no formation epoch on purpose: a new OPEN does not make an
    already used situation new.
    """

    def __init__(self, connection) -> None:
        self._state = OwnerStateStore(connection)

    def get(self, *, set_id: str, set_version: str, symbol: str) -> SetRearmState:
        return _state_from_record(self._record(set_id, set_version, symbol))

    def may_match(self, *, set_id: str, set_version: str, symbol: str, cutoff: datetime) -> bool:
        state = self.get(set_id=set_id, set_version=set_version, symbol=symbol)
        if not state.armed:
            return False
        return state.reset_cutoff is None or _utc(cutoff) > state.reset_cutoff

    def consume(
        self, *, set_id: str, set_version: str, symbol: str, cutoff: datetime, decision_cycle_id: str
    ) -> SetRearmState:
        record = self._record(set_id, set_version, symbol)
        current = _state_from_record(record)
        cutoff = _utc(cutoff)
        if current.decision_cycle_id == decision_cycle_id and current.consumed_cutoff == cutoff:
            return current
        if not self.may_match(set_id=set_id, set_version=set_version, symbol=symbol, cutoff=cutoff):
            raise SetRearmConflict("this market situation already produced a decision cycle")
        payload = _payload(
            armed=False, consumed_cutoff=cutoff, decision_cycle_id=decision_cycle_id, reset_cutoff=None, evidence=None
        )
        return self._write(record, set_id, set_version, symbol, payload)

    def observe_reset(
        self,
        *,
        set_id: str,
        set_version: str,
        symbol: str,
        cutoff: datetime,
        formation_predicate: TriggerResult,
        evidence_digest: str,
    ) -> SetRearmState:
        """Re-arm only on an authoritative FALSE evaluated after the match."""

        record = self._record(set_id, set_version, symbol)
        current = _state_from_record(record)
        cutoff = _utc(cutoff)
        if (
            current.armed
            or formation_predicate is not TriggerResult.FALSE
            or current.consumed_cutoff is None
            or cutoff <= current.consumed_cutoff
        ):
            return current
        payload = _payload(
            armed=True,
            consumed_cutoff=current.consumed_cutoff,
            decision_cycle_id=current.decision_cycle_id,
            reset_cutoff=cutoff,
            evidence=evidence_digest,
        )
        return self._write(record, set_id, set_version, symbol, payload)

    def _record(self, set_id: str, set_version: str, symbol: str) -> OwnerStateRecord | None:
        return self._state.get(owner=_OWNER, state_type=_STATE_TYPE, state_id=_key(set_id, set_version, symbol))

    def _write(
        self,
        record: OwnerStateRecord | None,
        set_id: str,
        set_version: str,
        symbol: str,
        payload: dict[str, Any],
    ) -> SetRearmState:
        key = _key(set_id, set_version, symbol)
        if record is None:
            stored, _ = self._state.put_if_absent(owner=_OWNER, state_type=_STATE_TYPE, state_id=key, payload=payload)
        else:
            stored = self._state.compare_and_set(
                owner=_OWNER,
                state_type=_STATE_TYPE,
                state_id=key,
                expected_revision=record.revision,
                payload=payload,
            )
        return _state_from_record(stored)


def _key(set_id: str, set_version: str, symbol: str) -> str:
    return f"{set_id}:{set_version}:{symbol.upper()}"


def _payload(
    *,
    armed: bool,
    consumed_cutoff: datetime | None,
    decision_cycle_id: str | None,
    reset_cutoff: datetime | None,
    evidence: str | None,
) -> dict[str, Any]:
    return {
        "set_rearm_state": {
            "state_version": 1,
            "armed": armed,
            "consumed_cutoff": None if consumed_cutoff is None else consumed_cutoff.isoformat(),
            "decision_cycle_id": decision_cycle_id,
            "reset_cutoff": None if reset_cutoff is None else reset_cutoff.isoformat(),
            "reset_evidence_digest": evidence,
        }
    }


def _state_from_record(record: OwnerStateRecord | None) -> SetRearmState:
    if record is None:
        return SetRearmState(armed=True, consumed_cutoff=None, decision_cycle_id=None, reset_cutoff=None)
    body = record.payload["set_rearm_state"]
    return SetRearmState(
        armed=bool(body["armed"]),
        consumed_cutoff=_optional_time(body["consumed_cutoff"]),
        decision_cycle_id=body["decision_cycle_id"],
        reset_cutoff=_optional_time(body["reset_cutoff"]),
    )


def _optional_time(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise SetRearmConflict("cutoff must include a timezone")
    return value.astimezone(UTC)


__all__ = ["SetRearmConflict", "SetRearmState", "SetRearmStore"]
