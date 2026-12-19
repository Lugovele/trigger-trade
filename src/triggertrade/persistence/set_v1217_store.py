"""Opt-in durable v1.2.17 Set situation publication.

The caller must supply already-qualified, versioned Set facts and its exact
frozen invalidation condition. This module makes no new Trigger policy.
Operate inside one PostgresUnitOfWork for atomic state and outbox commit.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from triggertrade.canonical_json import canonical_json_digest
from triggertrade.set_engine.cancellation import _condition_definitions
from triggertrade.set_engine.situation_v1217 import (
    SetSituationV1217Request, SetSituationV1217Result, resolve_set_situation_v1217,
)

from .durable_messages import DurableMessageStore
from .postgres import OwnerStateConflict, OwnerStateStore, PostgresPersistenceError


class SetV1217Conflict(PostgresPersistenceError):
    """A situation or frozen condition was replayed with changed content."""


@dataclass(frozen=True)
class SetV1217Record:
    situation: SetSituationV1217Result
    result_inserted: bool
    outbox_inserted: bool


class SetV1217Store:
    def __init__(self, connection) -> None:
        self._state = OwnerStateStore(connection)
        self._messages = DurableMessageStore(connection)

    def resolve_and_record(
        self, *, request: SetSituationV1217Request,
        frozen_condition: Mapping[str, Any] | None,
    ) -> SetV1217Record:
        situation = resolve_set_situation_v1217(request)
        if situation.handoff is None:
            return SetV1217Record(situation, False, False)
        if not isinstance(frozen_condition, Mapping):
            raise ValueError("matched v1.2.17 situation requires its frozen invalidation condition")
        validity = situation.handoff["market_handoff"]["situation_validity"]
        condition_id = validity["frozen_condition_record_id"]
        definitions = _condition_definitions(frozen_condition, fallback_condition_id=None)
        if not definitions:
            raise ValueError("frozen invalidation condition has no valid predicates")
        frozen = {
            "set_frozen_condition": {
                "schema_version": "SET_FROZEN_CONDITION_V1217_V1",
                "condition_record_id": condition_id,
                "frozen_condition_record_id": condition_id,
                "condition_id": definitions[0].condition_id,
                "decision_cycle_id": situation.decision_cycle_id,
                "set_result_id": situation.set_result_id,
                "symbol": request.symbol,
                "formation_epoch": request.formation_epoch_id,
                "configuration_binding_digest": request.set_provenance["configuration_content_digest"],
                "source_evidence_digest": request.source_evidence_digest,
                "source_condition": dict(frozen_condition),
            }
        }
        result = {
            "set_v1217_situation": {
                "methodology_version": "v1.2.17",
                "market_handoff_contract_version": 5,
                "formation_epoch_id": request.formation_epoch_id,
                "evaluation_event_ids": sorted(request.evaluation_event_ids),
                "source_evidence_digest": request.source_evidence_digest,
                "handoff": situation.handoff,
                "frozen_condition_digest": canonical_json_digest(frozen),
            }
        }
        formation_binding = {
            "set_v1217_formation_binding": {
                "methodology_version": "v1.2.17",
                "symbol": request.symbol,
                "formation_epoch_id": request.formation_epoch_id,
                "set_provenance": dict(request.set_provenance),
                "set_result_id": situation.set_result_id,
                "decision_cycle_id": situation.decision_cycle_id,
            }
        }
        formation_id = "v1217-formation-" + canonical_json_digest({
            "symbol": request.symbol, "formation_epoch_id": request.formation_epoch_id,
        })[:32]
        try:
            binding_record, _ = self._state.put_if_absent(
                owner="SET", state_type="SET_V1217_FORMATION_BINDING",
                state_id=formation_id, payload=formation_binding,
            )
            state, inserted = self._state.put_if_absent(
                owner="SET", state_type="SET_V1217_SITUATION",
                state_id=situation.set_result_id, payload=result,
            )
            frozen_record, _ = self._state.put_if_absent(
                owner="SET", state_type="SET_FROZEN_CONDITION",
                state_id=condition_id, payload=frozen,
            )
        except OwnerStateConflict as exc:
            raise SetV1217Conflict("Set situation or frozen condition identity changed") from exc
        if (
            binding_record.payload_digest != canonical_json_digest(formation_binding)
            or state.payload_digest != canonical_json_digest(result)
            or frozen_record.payload_digest != canonical_json_digest(frozen)
        ):
            raise SetV1217Conflict("Set replay content changed")
        outbox, _, outbox_inserted = self._messages.append_frontier_outbox(
            scope_key=f"SET_V1217:{request.symbol}:{request.formation_epoch_id}",
            message_id=situation.decision_cycle_id,
            producer="Set", consumer="Position", message_type="MARKET_HANDOFF",
            message_version="5", payload=situation.handoff,
            aggregate_id=situation.set_result_id,
            causation_id=request.evaluation_event_ids[0],
            correlation_id=situation.decision_cycle_id,
            dedupe_key=f"MARKET_HANDOFF_V5:{situation.set_result_id}",
        )
        if outbox.payload_digest != canonical_json_digest(situation.handoff):
            raise SetV1217Conflict("Set outbox replay changed content")
        return SetV1217Record(situation, inserted, outbox_inserted)
