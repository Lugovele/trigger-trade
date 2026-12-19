"""Opt-in immutable v1.2.17 situation-to-order lineage record.

This is a pre-submission identity check, not exchange submission authority.
The caller operates within one PostgresUnitOfWork and still needs the current
Portfolio hold and Lifecycle start gate.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from triggertrade.canonical_json import canonical_json_digest
from triggertrade.contracts.v1217 import (
    validate_approve_reject_v6_construction, validate_approve_reject_v6_initial,
    validate_market_handoff_v5,
)
from triggertrade.lifecycle_start_gate import match_lifecycle_start_gate
from triggertrade.order_specs import validate_order_spec_for_construction

from .position_config_pin_store import PositionConfigPinStore
from .postgres import OwnerStateConflict, OwnerStateStore, PostgresPersistenceError


class V1217OrderLineageError(PostgresPersistenceError):
    pass


class V1217OrderLineageStore:
    def __init__(self, connection) -> None:
        self._state = OwnerStateStore(connection)
        self._pins = PositionConfigPinStore(connection)

    def record(
        self, *, construction_result: Mapping[str, Any], order_spec: Mapping[str, Any],
        submit_authorized: Mapping[str, Any],
    ) -> tuple[dict[str, Any], bool]:
        spec = validate_order_spec_for_construction(
            construction_result=construction_result, order_spec=order_spec, allow_v1217=True,
        ).to_payload()["order_spec"]
        gate = match_lifecycle_start_gate(order_spec=order_spec, submit_authorized=submit_authorized)
        if gate.order_spec_id != spec["order_spec_id"]:
            raise V1217OrderLineageError("Lifecycle gate does not identify Order Spec")
        set_state = self._state.get(owner="SET", state_type="SET_V1217_SITUATION", state_id=spec["set_result_id"])
        position_state = self._state.get(owner="Position", state_type="position_opportunity_v1217", state_id=spec["position_decision_id"])
        portfolio_state = self._state.get(owner="Portfolio", state_type="portfolio_grant_decision", state_id=spec["position_decision_id"])
        pin = self._pins.get_by_position_decision_id(position_decision_id=spec["position_decision_id"])
        if any(value is None for value in (set_state, position_state, portfolio_state, pin)):
            raise V1217OrderLineageError("v1.2.17 lineage requires all persisted owner decisions and Position pin")
        set_body = set_state.payload["set_v1217_situation"]
        handoff = validate_market_handoff_v5(set_body["handoff"])
        position_body = position_state.payload["position_opportunity_state"]
        initial = validate_approve_reject_v6_initial({"position_decision": position_body["decision"]})
        validated_construction = validate_approve_reject_v6_construction(
            construction_result, initial_decision=initial,
        )
        portfolio_body = portfolio_state.payload["portfolio_grant_decision"]
        binding = portfolio_body.get("v1217_configuration_binding")
        if not isinstance(binding, Mapping):
            raise V1217OrderLineageError("Portfolio configuration pin is absent")
        if (
            canonical_json_digest(handoff) != pin.pin.market_handoff_digest
            or pin.pin.configuration_content_digest != position_body["source_configuration"]["content_digest"]
            or canonical_json_digest(handoff) != canonical_json_digest(position_body["source_contracts"]["market_handoff"])
            or canonical_json_digest(initial) != canonical_json_digest(portfolio_body["approved_decision"])
        ):
            raise V1217OrderLineageError("owner decisions do not share pinned evidence")
        for field in ("decision_cycle_id", "set_result_id", "symbol"):
            if spec[field] != handoff["market_handoff"][field]:
                raise V1217OrderLineageError(f"Order Spec {field} differs from situation")
        if spec["direction"] != initial["position_decision"]["direction_decision"]:
            raise V1217OrderLineageError("Order Spec direction differs from Position side")
        grant = portfolio_body.get("capital_grant")
        if not isinstance(grant, Mapping) or grant["capital_and_limits"]["capital_grant_id"] != spec["capital_grant_id"]:
            raise V1217OrderLineageError("Order Spec grant differs from Portfolio decision")
        lineage: dict[str, Any] = {
            "v1217_order_lineage": {
                "methodology_version": "v1.2.17",
                "market_handoff_contract_version": 5,
                "approve_reject_contract_version": 6,
                "order_spec_contract_version": 5,
                "decision_cycle_id": spec["decision_cycle_id"],
                "set_result_id": spec["set_result_id"],
                "position_decision_id": spec["position_decision_id"],
                "capital_grant_id": spec["capital_grant_id"],
                "construction_result_id": spec["construction_result_id"],
                "order_spec_id": spec["order_spec_id"],
                "authorization_id": gate.authorization_id,
                "tranche_id": spec["tranche_id"],
                "symbol": spec["symbol"], "direction": spec["direction"],
                "set_configuration": handoff["market_handoff"]["set_provenance"],
                "set_source_evidence_digest": set_body["source_evidence_digest"],
                "market_handoff_digest": canonical_json_digest(handoff),
                "position_configuration": {
                    "id": pin.pin.configuration_id,
                    "version": pin.pin.configuration_version,
                    "content_digest": pin.pin.configuration_content_digest,
                },
                "portfolio_configuration": dict(binding),
                "construction_digest": canonical_json_digest(validated_construction),
                "order_spec_digest": gate.order_spec_digest,
                "submit_authorized_digest": gate.submit_authorized_digest,
            }
        }
        try:
            record, inserted = self._state.put_if_absent(
                owner="Lifecycle", state_type="V1217_ORDER_LINEAGE",
                state_id=spec["order_spec_id"], payload=lineage,
            )
        except OwnerStateConflict as exc:
            raise V1217OrderLineageError("Order Spec lineage changed under same identity") from exc
        if record.payload_digest != canonical_json_digest(lineage):
            raise V1217OrderLineageError("persisted order lineage digest differs")
        return record.payload, inserted
