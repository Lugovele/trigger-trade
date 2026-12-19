"""Durable Portfolio grant evaluation and non-reserving issue for B8B."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal
import json
from typing import Any

from triggertrade.canonical_json import canonical_json_digest
from triggertrade.portfolio_grants import (
    PortfolioGrantEvaluation,
    PortfolioGrantPolicy,
    PortfolioGrantStatus,
    evaluate_portfolio_grant,
    validate_approved_initial_decision,
)
from triggertrade.portfolio_state import PortfolioState

from .capital_grant_store import CapitalGrantConflict, CapitalGrantRecord, CapitalGrantStore
from .position_config_pin_store import PositionConfigPinStore
from .postgres import OwnerStateConflict, OwnerStateStore, PostgresPersistenceError


class PortfolioGrantDecisionConflict(PostgresPersistenceError):
    """Raised when a Portfolio grant decision replays with different content."""


@dataclass(frozen=True)
class PortfolioGrantDecisionRecord:
    grant_decision_id: str
    position_decision_id: str
    status: str
    primary_reason: str
    payload: dict[str, Any]
    payload_digest: str
    capital_grant: CapitalGrantRecord | None = None


class PortfolioGrantDecisionStore:
    """Evaluate and persist B8B Portfolio grant outcomes atomically."""

    def __init__(self, connection) -> None:
        self._connection = connection
        self._owner_state = OwnerStateStore(connection)
        self._grants = CapitalGrantStore(connection)
        self._position_pins = PositionConfigPinStore(connection)

    def evaluate_and_record(
        self,
        *,
        grant_decision_id: str,
        capital_grant_id: str,
        approved_decision: dict[str, Any],
        portfolio_state: PortfolioState,
        policy: PortfolioGrantPolicy,
        venue_facts: dict[str, Any],
        as_of: str,
        allow_v1217: bool = False,
        portfolio_config_identity: dict[str, str] | None = None,
    ) -> tuple[PortfolioGrantDecisionRecord, bool]:
        binding = None
        if allow_v1217:
            binding = _v1217_portfolio_binding(portfolio_config_identity, policy)
        parsed_decision = validate_approved_initial_decision(approved_decision, allow_v1217=allow_v1217)
        position_decision_id = str(parsed_decision.to_payload()["position_decision"]["position_decision_id"])
        if allow_v1217:
            position_state = self._owner_state.get(
                owner="Position", state_type="position_opportunity_v1217", state_id=position_decision_id,
            )
            pin = self._position_pins.get_by_position_decision_id(position_decision_id=position_decision_id)
            if position_state is None or pin is None:
                raise PortfolioGrantDecisionConflict("v1.2.17 grant requires persisted Position decision and pin")
            source = position_state.payload["position_opportunity_state"]
            if (
                canonical_json_digest({"position_decision": source["decision"]}) != canonical_json_digest(parsed_decision.to_payload())
                or pin.pin.configuration_content_digest != source["source_configuration"]["content_digest"]
                or pin.pin.market_handoff_digest != canonical_json_digest(source["source_contracts"]["market_handoff"])
            ):
                raise PortfolioGrantDecisionConflict("v1.2.17 grant decision differs from pinned Position evidence")
        existing = self._owner_state.get(
            owner="Portfolio",
            state_type="portfolio_grant_decision",
            state_id=position_decision_id,
        )
        if existing is not None:
            if allow_v1217 and existing.payload["portfolio_grant_decision"].get("v1217_configuration_binding") != binding:
                raise PortfolioGrantDecisionConflict("v1.2.17 Portfolio configuration changed under an active decision")
            record = _record_from_payload(existing.payload, existing.payload_digest, capital_grant=None)
            stored_decision = record.payload["portfolio_grant_decision"]["approved_decision"]
            if canonical_json_digest(stored_decision) != canonical_json_digest(parsed_decision.to_payload()):
                raise PortfolioGrantDecisionConflict("Portfolio grant decision already exists for a different approved decision")
            grant_record = self._repair_allowed_grant(record, allow_v1217=allow_v1217)
            return _record_from_payload(existing.payload, existing.payload_digest, capital_grant=grant_record), False

        evaluation = evaluate_portfolio_grant(
            grant_decision_id=grant_decision_id,
            capital_grant_id=capital_grant_id,
            approved_decision=approved_decision,
            portfolio_state=portfolio_state,
            policy=policy,
            venue_facts=venue_facts,
            as_of=as_of,
            allow_v1217=allow_v1217,
        )
        payload = evaluation.to_payload()
        if binding is not None:
            payload["portfolio_grant_decision"]["v1217_configuration_binding"] = binding
        digest = canonical_json_digest(payload)
        position_decision_id = _position_decision_id(evaluation)
        try:
            state, inserted = self._owner_state.put_if_absent(
                owner="Portfolio",
                state_type="portfolio_grant_decision",
                state_id=position_decision_id,
                payload=payload,
            )
        except OwnerStateConflict as exc:
            replayed = self._existing_same_decision(position_decision_id, parsed_decision.to_payload(), allow_v1217=allow_v1217, binding=binding)
            if replayed is not None:
                return replayed, False
            raise PortfolioGrantDecisionConflict("Portfolio grant decision already exists with different content") from exc
        if state.payload_digest != digest:
            replayed = self._existing_same_decision(position_decision_id, parsed_decision.to_payload(), allow_v1217=allow_v1217, binding=binding)
            if replayed is not None:
                return replayed, False
            raise PortfolioGrantDecisionConflict("Portfolio grant decision already exists with different content")
        grant_record = None
        if evaluation.status is PortfolioGrantStatus.ALLOWED and evaluation.capital_grant is not None:
            try:
                grant_record, _ = self._grants.issue(
                    approved_decision=evaluation.approved_decision.to_payload(),
                    capital_grant=evaluation.capital_grant.to_payload(),
                    allow_v1217=allow_v1217,
                )
            except CapitalGrantConflict as exc:
                raise PortfolioGrantDecisionConflict("Capital grant already exists with different content") from exc
        return _record_from_payload(state.payload, state.payload_digest, capital_grant=grant_record), inserted

    def get_by_position_decision_id(self, *, position_decision_id: str) -> PortfolioGrantDecisionRecord | None:
        state = self._owner_state.get(
            owner="Portfolio",
            state_type="portfolio_grant_decision",
            state_id=position_decision_id,
        )
        if state is None:
            return None
        grant = CapitalGrantStore(self._connection).get_by_position_decision(position_decision_id=position_decision_id)
        return _record_from_payload(state.payload, state.payload_digest, capital_grant=grant)

    def _existing_same_decision(
        self,
        position_decision_id: str,
        approved_decision: dict[str, Any],
        *, allow_v1217: bool = False, binding: dict[str, str] | None = None,
    ) -> PortfolioGrantDecisionRecord | None:
        existing = self._owner_state.get(
            owner="Portfolio",
            state_type="portfolio_grant_decision",
            state_id=position_decision_id,
        )
        if existing is None:
            return None
        record = _record_from_payload(existing.payload, existing.payload_digest, capital_grant=None)
        stored_decision = record.payload["portfolio_grant_decision"]["approved_decision"]
        if allow_v1217 and record.payload["portfolio_grant_decision"].get("v1217_configuration_binding") != binding:
            return None
        if canonical_json_digest(stored_decision) != canonical_json_digest(approved_decision):
            return None
        grant_record = self._repair_allowed_grant(record, allow_v1217=allow_v1217)
        return _record_from_payload(existing.payload, existing.payload_digest, capital_grant=grant_record)

    def _repair_allowed_grant(self, record: PortfolioGrantDecisionRecord, *, allow_v1217: bool = False) -> CapitalGrantRecord | None:
        state = record.payload["portfolio_grant_decision"]
        if state["status"] != PortfolioGrantStatus.ALLOWED.value or state["capital_grant"] is None:
            return None
        try:
            grant_record, _ = self._grants.issue(
                approved_decision=state["approved_decision"],
                capital_grant=state["capital_grant"],
                allow_v1217=allow_v1217,
            )
        except CapitalGrantConflict as exc:
            raise PortfolioGrantDecisionConflict("Capital grant already exists with different content") from exc
        return grant_record


def _position_decision_id(evaluation: PortfolioGrantEvaluation) -> str:
    return str(evaluation.approved_decision.to_payload()["position_decision"]["position_decision_id"])


def _v1217_portfolio_binding(identity: dict[str, str] | None, policy: PortfolioGrantPolicy) -> dict[str, str]:
    if not isinstance(identity, dict) or set(identity) != {"configuration_id", "configuration_version", "configuration_content_digest"}:
        raise PortfolioGrantDecisionConflict("v1.2.17 Portfolio configuration identity is required")
    expected = canonical_json_digest(asdict(policy))
    if (
        not isinstance(identity["configuration_id"], str) or not identity["configuration_id"]
        or not isinstance(identity["configuration_version"], str) or not identity["configuration_version"]
        or identity["configuration_content_digest"] != expected
    ):
        raise PortfolioGrantDecisionConflict("v1.2.17 Portfolio configuration digest does not match policy")
    return dict(identity)


def _record_from_payload(
    payload: dict[str, Any],
    payload_digest: str,
    *,
    capital_grant: CapitalGrantRecord | None,
) -> PortfolioGrantDecisionRecord:
    state = payload["portfolio_grant_decision"]
    decision = state["approved_decision"]["position_decision"]
    return PortfolioGrantDecisionRecord(
        grant_decision_id=str(state["grant_decision_id"]),
        position_decision_id=str(decision["position_decision_id"]),
        status=str(state["status"]),
        primary_reason=str(state["primary_reason"]),
        payload=json.loads(json.dumps(payload), parse_float=Decimal),
        payload_digest=payload_digest,
        capital_grant=capital_grant,
    )
