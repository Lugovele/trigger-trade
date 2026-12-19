"""Side-free, pure v1.2.17 Set situation construction.

This does not activate old Set definitions or replace the durable v4 handler.
Only an explicitly versioned caller can supply qualified Trigger evidence.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from triggertrade.canonical_json import canonical_json_digest
from triggertrade.contracts.v1217 import validate_market_handoff_v5


@dataclass(frozen=True)
class SetSituationV1217Request:
    formation_epoch_id: str
    formation_result: str
    evaluation_event_ids: tuple[str, ...]
    source_evidence_digest: str
    set_provenance: Mapping[str, Any]
    snapshot: Mapping[str, Any]
    matched_constituents: Sequence[Mapping[str, Any]]
    metric_observations: Sequence[Mapping[str, Any]]
    instrument: Mapping[str, Any]
    volatility: Mapping[str, Any]
    reference_geometry: Mapping[str, Any]
    entry_context: Mapping[str, Any]
    sl_context: Mapping[str, Any]
    tp_context: Mapping[str, Any]
    situation_validity: Mapping[str, Any]
    symbol: str
    created_at: str


@dataclass(frozen=True)
class SetSituationV1217Result:
    status: str
    reason_code: str
    decision_cycle_id: str | None
    set_result_id: str | None
    handoff: dict[str, Any] | None


def resolve_set_situation_v1217(request: SetSituationV1217Request) -> SetSituationV1217Result:
    """Qualify and identify a situation; never select or export a trade side."""

    if request.created_at != request.snapshot.get("matched_at"):
        raise ValueError("v1.2.17 pure Set situation requires a frozen match-time creation timestamp")
    if request.formation_result != "TRUE":
        return SetSituationV1217Result("UNMATCHED", "FORMATION_NOT_TRUE", None, None, None)
    if not request.evaluation_event_ids or len(request.evaluation_event_ids) != len(set(request.evaluation_event_ids)):
        return SetSituationV1217Result("UNMATCHED", "FORMATION_EVENTS_INVALID", None, None, None)
    if not request.matched_constituents:
        return SetSituationV1217Result("UNMATCHED", "NO_QUALIFIED_TRIGGERS", None, None, None)
    basis = {
        "methodology": "v1.2.17",
        "formation_epoch_id": request.formation_epoch_id,
        "evaluation_event_ids": sorted(request.evaluation_event_ids),
        "source_evidence_digest": request.source_evidence_digest,
        "set_configuration_digest": request.set_provenance.get("configuration_content_digest"),
        "set_provenance": request.set_provenance,
        "snapshot": request.snapshot,
        "symbol": request.symbol,
        "created_at": request.created_at,
        "instrument": request.instrument,
        "volatility": request.volatility,
        "handoff_evidence_digest": canonical_json_digest({
            "matched_constituents": list(request.matched_constituents),
            "metric_observations": list(request.metric_observations),
            "reference_geometry": request.reference_geometry,
            "entry_context": request.entry_context,
            "sl_context": request.sl_context,
            "tp_context": request.tp_context,
            "situation_validity": request.situation_validity,
        }),
    }
    identity = canonical_json_digest(basis)
    body = {
        "contract_version": 5,
        "decision_cycle_id": f"decision-cycle-v1217-{identity[:32]}",
        "set_result_id": f"set-result-v1217-{identity[32:]}",
        "symbol": request.symbol,
        "created_at": request.created_at,
        "set_provenance": dict(request.set_provenance),
        "snapshot": dict(request.snapshot),
        "matched_constituents": [dict(item) for item in request.matched_constituents],
        "metric_observations": [dict(item) for item in request.metric_observations],
        "instrument": dict(request.instrument),
        "volatility": dict(request.volatility),
        "reference_geometry": dict(request.reference_geometry),
        "entry_context": dict(request.entry_context),
        "sl_context": dict(request.sl_context),
        "tp_context": dict(request.tp_context),
        "situation_validity": dict(request.situation_validity),
        "set_numeric_policy_version": "TT_SET_NUMERIC_V1",
    }
    validated = validate_market_handoff_v5({"market_handoff": body})
    return SetSituationV1217Result("MATCHED", "MATCHED", body["decision_cycle_id"], body["set_result_id"], validated)
