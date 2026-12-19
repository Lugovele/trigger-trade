"""Opt-in durable v1.2.17 Position initial decision and configuration pin.

Call within a PostgresUnitOfWork so the pin, state and outbox commit together.
The historical v4/v5 PositionOpportunityStore is unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from triggertrade.canonical_json import canonical_json_digest
from triggertrade.contracts.v1217 import validate_market_handoff_v5
from triggertrade.position_config_pins import position_rules_content_digest
from triggertrade.position_rules.handler import _rules_version_payload
from triggertrade.position_rules.v1217 import (
    PositionDirectionPolicy, PositionV1217Opportunity,
    evaluate_position_v1217, position_decision_identity_v1217,
    valid_direction_policy_v1217,
)
from triggertrade.rules.trading import TradingRulesVersion

from .durable_messages import DurableMessageStore
from .position_config_pin_store import PositionConfigPinStore
from .postgres import OwnerStateConflict, OwnerStateStore, PostgresPersistenceError


class PositionV1217Conflict(PostgresPersistenceError):
    """A decision/cycle was replayed with changed evidence or configuration."""


@dataclass(frozen=True)
class PositionV1217Record:
    opportunity: PositionV1217Opportunity
    payload_digest: str
    inserted: bool


class PositionV1217Store:
    def __init__(self, connection) -> None:
        self._state = OwnerStateStore(connection)
        self._pins = PositionConfigPinStore(connection)
        self._messages = DurableMessageStore(connection)

    def evaluate_and_record(
        self, *, market_handoff: Mapping[str, Any], rules_version: TradingRulesVersion,
        occurred_at: str, direction_policy: PositionDirectionPolicy | None,
    ) -> PositionV1217Record:
        handoff = validate_market_handoff_v5(market_handoff)
        policy = valid_direction_policy_v1217(direction_policy, rules_version)
        policy_digest = None if policy is None else policy.content_digest
        position_decision_id = position_decision_identity_v1217(
            market_handoff=handoff, rules_version=rules_version,
            direction_policy_digest=policy_digest,
        )
        # P17 pin precedes any policy evaluation or initial decision emission.
        self._pins.pin(
            position_decision_id=position_decision_id, market_handoff=handoff,
            rules_version=rules_version, pinned_at=occurred_at, allow_v1217=True,
        )
        opportunity = evaluate_position_v1217(
            market_handoff=handoff, rules_version=rules_version,
            occurred_at=occurred_at, direction_policy=policy,
        )
        if opportunity.evaluation.position_decision_id != position_decision_id:
            raise PositionV1217Conflict("Position identity changed after configuration pin")
        payload = {
            "position_opportunity_state": {
                "state_version": 2,
                "methodology_version": "v1.2.17",
                "market_handoff_contract_version": 5,
                "approve_reject_contract_version": 6,
                "source_contracts": {"market_handoff": handoff},
                "source_configuration": {
                    "rules_version_id": rules_version.rules_version_id,
                    "version": rules_version.version,
                    "content_digest": position_rules_content_digest(rules_version),
                    "rules_version": _rules_version_payload(rules_version),
                },
                "evaluation": opportunity.evaluation.to_payload()["position_opportunity"],
                "decision": opportunity.initial_decision["position_decision"],
            }
        }
        try:
            state, inserted = self._state.put_if_absent(
                owner="Position", state_type="position_opportunity_v1217",
                state_id=position_decision_id, payload=payload,
            )
        except OwnerStateConflict as exc:
            raise PositionV1217Conflict("Position decision identity has conflicting content") from exc
        if state.payload_digest != canonical_json_digest(payload):
            raise PositionV1217Conflict("Position state changed under the same identity")
        decision = opportunity.initial_decision["position_decision"]
        outbox, _ = self._messages.append_outbox(
            message_id=decision["event_id"], producer="Position", consumer="Portfolio",
            message_type="APPROVE_REJECT", message_version="6",
            payload=opportunity.initial_decision,
            aggregate_id=position_decision_id,
            causation_id=decision["set_result_id"],
            correlation_id=decision["decision_cycle_id"],
            dedupe_key=f"OPPORTUNITY_DECISION_V6:{position_decision_id}",
        )
        if outbox.payload_digest != canonical_json_digest(opportunity.initial_decision):
            raise PositionV1217Conflict("Position outbox replay changed content")
        return PositionV1217Record(opportunity, state.payload_digest, inserted)
