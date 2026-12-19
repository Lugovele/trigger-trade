"""Versioned v1.2.17 structural wire definitions.

The canonical JSON rendering is docs/trading-methodology/schemas/v1.2.17/wire.schema.json.
Semantic cross-field and causal checks remain in contracts.v1217.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from ._approved_wire_schema import WIRE_SCHEMA as LEGACY_SCHEMA


def _obj(fields: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}


def _text() -> dict[str, Any]:
    return {"type": "string", "minLength": 1}


def _time() -> dict[str, Any]:
    return {"type": "string", "format": "date-time"}


def _decimal() -> dict[str, Any]:
    return {"type": "string", "pattern": r"^-?(0|[1-9][0-9]*)(\.[0-9]+)?$"}


def _nullable(item: dict[str, Any]) -> dict[str, Any]:
    return {"anyOf": [item, {"type": "null"}]}


_DIGEST = {"type": "string", "pattern": r"^[0-9a-f]{64}$"}
_LEVEL = _obj({
    "level_id": _text(), "level_type": _text(), "price": _decimal(),
    "timeframe": _text(), "formed_at": _nullable(_time()),
    "confirmed_at": _nullable(_time()), "available_at": _time(),
    "source_metric": _nullable(_text()),
    "age_seconds": {"type": "integer", "minimum": 0},
    "relative_position": {"enum": ["BELOW_REFERENCE", "AT_REFERENCE", "ABOVE_REFERENCE"]},
})
_BINDING = _obj({
    "binding_id": _text(), "role_id": _text(), "core_set_id": _text(),
    "core_set_constituent_id": _text(), "trigger_id": _text(),
    "trigger_version": _text(), "trigger_occurrence_id": _text(),
    "reference_key": _nullable(_text()), "indicator_id": _nullable(_text()),
    "timeframe": _text(), "level_id": _text(),
})
_CONTEXT = _obj({
    "set_family": {"enum": ["TREND_CONTINUATION", "RANGE", "BREAKOUT_RECLAIM", "GENERIC"]},
    "thesis_reference_policy": {"enum": ["REQUIRED", "PREFERRED", "NONE"]},
    "thesis_reference_level_id": _nullable(_text()),
    "origin_binding": _nullable(_BINDING),
})
_MARKET_HANDOFF = _obj({
    "contract_version": {"const": 5},
    "decision_cycle_id": _text(), "set_result_id": _text(), "symbol": _text(),
    "created_at": _time(),
    "set_provenance": _obj({
        "set_id": _text(), "set_version": _text(), "core_set_id": _text(),
        "set_family": {"enum": ["TREND_CONTINUATION", "RANGE", "BREAKOUT_RECLAIM", "GENERIC"]},
        "configuration_content_digest": _DIGEST,
    }),
    "snapshot": _obj({
        "matched_at": _time(), "market_snapshot_at": _time(),
        "market_snapshot_id": _text(), "set_match_reference_price": _decimal(),
        "reference_price_basis": {"const": "LAST_TRADED_PRICE"},
        "reference_price_observed_at": _time(), "reference_price_source": _text(),
    }),
    "matched_constituents": {"type": "array", "minItems": 1, "items": _obj({
        "core_set_constituent_id": _text(), "trigger_id": _text(),
        "trigger_version": _text(), "trigger_occurrence_id": _text(),
        "qualified_condition_id": _text(), "qualified_at": _time(),
        "evidence_available_at": _time(), "evidence_digest": _DIGEST,
        "metric_ids": {"type": "array", "items": _text(), "uniqueItems": True},
        "reference_level_ids": {"type": "array", "items": _text(), "uniqueItems": True},
    })},
    "metric_observations": {"type": "array", "items": _obj({
        "metric_id": _text(), "metric_version": _text(), "timeframe": _text(),
        "value": _decimal(), "observed_at": _time(), "available_at": _time(),
        "source_ref": _text(), "evidence_digest": _DIGEST,
    })},
    "instrument": _obj({"tick_size": _decimal(), "metadata_revision": _text(), "metadata_as_of": _time()}),
    "volatility": _obj({"atr_15m": _decimal(), "atr_pct_15m": _decimal()}),
    "reference_geometry": _obj({"levels": {"type": "array", "items": _LEVEL}}),
    "entry_context": _CONTEXT, "sl_context": _CONTEXT, "tp_context": _CONTEXT,
    "situation_validity": _obj({
        "valid_at_match": {"const": True}, "expires_at": _nullable(_time()),
        "frozen_condition_record_id": _text(), "invalidation_policy_id": _text(),
    }),
    "set_numeric_policy_version": {"const": "TT_SET_NUMERIC_V1"},
})
_CHECK = {"enum": ["PASS", "FAIL", "UNAVAILABLE"]}
_INITIAL = _obj({
    "contract_version": {"const": 6}, "event_variant": {"const": "OPPORTUNITY_DECISION"},
    "event_id": _text(), "occurred_at": _time(),
    "position_decision_id": _text(), "decision_cycle_id": _text(),
    "set_result_id": _text(), "symbol": _text(),
    "decision": {"enum": ["APPROVE", "REJECT"]},
    "direction_decision": {"enum": ["LONG", "SHORT", "NO_TRADE"]},
    "direction_policy_id": _nullable(_text()),
    "direction_policy_version": _nullable(_text()),
    "direction_policy_content_digest": _nullable(_DIGEST),
    "reason_code": _text(),
    "opportunity_checks": _obj({
        "configuration": _CHECK, "direction_decision": _CHECK,
        "market_context": _CHECK, "price_geometry": _CHECK,
        "minimum_rr": {"enum": ["PASS", "FAIL", "UNAVAILABLE", "NOT_APPLICABLE"]},
    }),
    "construction_gates": {"const": "NOT_YET_EVALUATED"},
})


def _expand_legacy_refs(value: Any) -> Any:
    if isinstance(value, dict):
        if set(value) == {"$ref"}:
            return _expand_legacy_refs(LEGACY_SCHEMA["$defs"][value["$ref"].removeprefix("#/$defs/")])
        return {key: _expand_legacy_refs(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_expand_legacy_refs(item) for item in value]
    return deepcopy(value)


def _construction(name: str) -> dict[str, Any]:
    result = _expand_legacy_refs(LEGACY_SCHEMA["$defs"][name])
    result["properties"]["position_construction_result"]["properties"]["contract_version"] = {"const": 6}
    return result


WIRE_SCHEMA_V1217: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "https://triggertrade.invalid/spec/v1.2.17/wire.schema.json",
    "$defs": {
        "MARKET_HANDOFF.v5": _obj({"market_handoff": _MARKET_HANDOFF}),
        "APPROVE_REJECT.v6.initial": _obj({"position_decision": _INITIAL}),
        "APPROVE_REJECT.v6.constructed": _construction("APPROVE_REJECT.constructed"),
        "APPROVE_REJECT.v6.failed": _construction("APPROVE_REJECT.failed"),
    },
}
