"""Explicit v1.2.17 wire validation; legacy v4/v5 contracts remain separate."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any
import copy
import math
import re
import json

from triggertrade.canonical_json import canonical_json_text

from ._v1217_wire_schema import WIRE_SCHEMA_V1217
from .schema_validator import SchemaValidationError, validate_wire_definition


class V1217ContractError(ValueError):
    """A v1.2.17 envelope is absent, contradictory, or causally invalid."""


def parse_v1217_contract(family: str, payload: Mapping[str, Any]):
    """Explicit version route; never changes the active legacy registry."""

    from .registry import ContractType, TargetContract

    if not isinstance(payload, Mapping):
        raise V1217ContractError("v1.2.17 contract envelope must be an object")
    if family == "MARKET_HANDOFF":
        checked = validate_market_handoff_v5(payload)
        return TargetContract(ContractType.MARKET_HANDOFF, 5, "MARKET_HANDOFF.v5", checked)
    if family == "APPROVE_REJECT":
        if "position_decision" in payload:
            checked = validate_approve_reject_v6_initial(payload)
            return TargetContract(ContractType.APPROVE_REJECT, 6, "APPROVE_REJECT.v6.initial", checked)
        checked = validate_approve_reject_v6_construction_shape(payload)
        suffix = "constructed" if checked["position_construction_result"]["outcome"] == "CONSTRUCTED" else "failed"
        return TargetContract(ContractType.APPROVE_REJECT, 6, f"APPROVE_REJECT.v6.{suffix}", checked)
    raise V1217ContractError(f"unsupported v1.2.17 contract family: {family}")


def validate_v1217_edge(
    *, producer: str, consumer: str, family: str, payload: Mapping[str, Any],
):
    approved = {
        ("Set", "Position", "MARKET_HANDOFF"),
        ("Position", "Portfolio", "APPROVE_REJECT"),
    }
    if (producer, consumer, family) not in approved:
        raise V1217ContractError("v1.2.17 producer/consumer edge is invalid")
    return parse_v1217_contract(family, payload)


def serialize_v1217_contract(family: str, payload: Mapping[str, Any]) -> str:
    return canonical_json_text(parse_v1217_contract(family, payload).to_payload())


def deserialize_v1217_contract(family: str, wire_text: str):
    def unique_pairs(pairs):
        body = {}
        for key, value in pairs:
            if key in body:
                raise V1217ContractError(f"duplicate JSON field: {key}")
            body[key] = value
        return body

    try:
        payload = json.loads(wire_text, object_pairs_hook=unique_pairs)
    except (ValueError, TypeError) as exc:
        raise V1217ContractError("invalid v1.2.17 JSON envelope") from exc
    return parse_v1217_contract(family, payload)


_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_FAMILIES = {"TREND_CONTINUATION", "RANGE", "BREAKOUT_RECLAIM", "GENERIC"}
_CONTEXT_POLICIES = {"REQUIRED", "PREFERRED", "NONE"}


def _object(value: Any, required: set[str], *, name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or set(value) != required:
        raise V1217ContractError(f"{name} fields are invalid")
    return value


def _text(value: Any, *, name: str) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise V1217ContractError(f"{name} must be nonempty text")
    return value


def _time(value: Any, *, name: str) -> datetime:
    raw = _text(value, name=name)
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise V1217ContractError(f"{name} must be RFC3339 time") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise V1217ContractError(f"{name} must include a timezone")
    return parsed


def _decimal(value: Any, *, name: str, positive: bool = False) -> Decimal:
    if not isinstance(value, str) or not re.fullmatch(r"-?(?:0|[1-9]\d*)(?:\.\d+)?", value):
        raise V1217ContractError(f"{name} must be a canonical decimal string")
    try:
        parsed = Decimal(value)
    except InvalidOperation as exc:
        raise V1217ContractError(f"{name} must be decimal") from exc
    if not parsed.is_finite() or (positive and parsed <= 0):
        raise V1217ContractError(f"{name} must be finite" + (" and positive" if positive else ""))
    return parsed


def _digest(value: Any, *, name: str) -> str:
    if not isinstance(value, str) or _DIGEST.fullmatch(value) is None:
        raise V1217ContractError(f"{name} must be a SHA-256 digest")
    return value


def _items(value: Any, *, name: str, nonempty: bool = False) -> list[Any]:
    if not isinstance(value, list) or (nonempty and not value):
        raise V1217ContractError(f"{name} must be a list" + (" with entries" if nonempty else ""))
    return value


def validate_market_handoff_v5(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the v5 situation and return a detached envelope, never a v4 projection."""

    try:
        validate_wire_definition("MARKET_HANDOFF.v5", payload, schema_document=WIRE_SCHEMA_V1217)
    except SchemaValidationError as exc:
        raise V1217ContractError(str(exc)) from exc
    envelope = _object(payload, {"market_handoff"}, name="MARKET_HANDOFF v5 envelope")
    body = _object(envelope["market_handoff"], {
        "contract_version", "decision_cycle_id", "set_result_id", "symbol", "created_at",
        "set_provenance", "snapshot", "matched_constituents", "metric_observations",
        "instrument", "volatility", "reference_geometry", "entry_context", "sl_context",
        "tp_context", "situation_validity", "set_numeric_policy_version",
    }, name="MARKET_HANDOFF v5")
    if body["contract_version"] != 5 or body["set_numeric_policy_version"] != "TT_SET_NUMERIC_V1":
        raise V1217ContractError("MARKET_HANDOFF v5 version or numeric policy is invalid")
    for key in ("decision_cycle_id", "set_result_id", "symbol"):
        _text(body[key], name=key)
    created_at = _time(body["created_at"], name="created_at")
    provenance = _object(body["set_provenance"], {
        "set_id", "set_version", "core_set_id", "set_family", "configuration_content_digest"
    }, name="set_provenance")
    for key in ("set_id", "set_version", "core_set_id"):
        _text(provenance[key], name=f"set_provenance.{key}")
    if provenance["set_family"] not in _FAMILIES:
        raise V1217ContractError("set_family is invalid")
    _digest(provenance["configuration_content_digest"], name="configuration_content_digest")
    snapshot = _object(body["snapshot"], {
        "matched_at", "market_snapshot_at", "market_snapshot_id", "set_match_reference_price",
        "reference_price_basis", "reference_price_observed_at", "reference_price_source"
    }, name="snapshot")
    matched_at = _time(snapshot["matched_at"], name="matched_at")
    if created_at < matched_at:
        raise V1217ContractError("handoff creation precedes the matched situation")
    if _time(snapshot["market_snapshot_at"], name="market_snapshot_at") > matched_at:
        raise V1217ContractError("snapshot is after match")
    if _time(snapshot["reference_price_observed_at"], name="reference_price_observed_at") > matched_at:
        raise V1217ContractError("reference price is after match")
    for key in ("market_snapshot_id", "reference_price_source"):
        _text(snapshot[key], name=f"snapshot.{key}")
    if snapshot["reference_price_basis"] != "LAST_TRADED_PRICE":
        raise V1217ContractError("reference price basis is invalid")
    _decimal(snapshot["set_match_reference_price"], name="set_match_reference_price", positive=True)
    instrument = _object(body["instrument"], {"tick_size", "metadata_revision", "metadata_as_of"}, name="instrument")
    _decimal(instrument["tick_size"], name="tick_size", positive=True)
    _text(instrument["metadata_revision"], name="metadata_revision")
    if _time(instrument["metadata_as_of"], name="metadata_as_of") > matched_at:
        raise V1217ContractError("instrument metadata is after match")
    volatility = _object(body["volatility"], {"atr_15m", "atr_pct_15m"}, name="volatility")
    for key in volatility:
        _decimal(volatility[key], name=key, positive=True)
    validity = _object(body["situation_validity"], {
        "valid_at_match", "expires_at", "frozen_condition_record_id", "invalidation_policy_id"
    }, name="situation_validity")
    if validity["valid_at_match"] is not True:
        raise V1217ContractError("situation must be valid at match")
    if validity["expires_at"] is not None and _time(validity["expires_at"], name="expires_at") <= matched_at:
        raise V1217ContractError("situation expires before match")
    for key in ("frozen_condition_record_id", "invalidation_policy_id"):
        _text(validity[key], name=key)
    levels_body = _object(body["reference_geometry"], {"levels"}, name="reference_geometry")
    level_ids: set[str] = set()
    level_by_id: dict[str, Mapping[str, Any]] = {}
    for level in _items(levels_body["levels"], name="reference_geometry.levels"):
        row = _object(level, {
            "level_id", "level_type", "price", "timeframe", "formed_at", "confirmed_at",
            "available_at", "source_metric", "age_seconds", "relative_position"
        }, name="reference level")
        level_id = _text(row["level_id"], name="level_id")
        if level_id in level_ids:
            raise V1217ContractError("duplicate level_id")
        level_ids.add(level_id)
        level_by_id[level_id] = row
        for key in ("level_type", "timeframe"):
            _text(row[key], name=key)
        _decimal(row["price"], name="level.price", positive=True)
        for key in ("formed_at", "confirmed_at"):
            if row[key] is not None and _time(row[key], name=key) > matched_at:
                raise V1217ContractError(f"{key} is after match")
        available_at = _time(row["available_at"], name="level.available_at")
        formed_at = None if row["formed_at"] is None else _time(row["formed_at"], name="formed_at")
        confirmed_at = None if row["confirmed_at"] is None else _time(row["confirmed_at"], name="confirmed_at")
        if (formed_at is not None and confirmed_at is not None and formed_at > confirmed_at) or (
            confirmed_at is not None and confirmed_at > available_at
        ) or (formed_at is not None and formed_at > available_at):
            raise V1217ContractError("level formation/confirmation/availability order is invalid")
        if available_at > matched_at:
            raise V1217ContractError("level is unavailable at match")
        if row["source_metric"] is not None:
            _text(row["source_metric"], name="source_metric")
        if type(row["age_seconds"]) is not int or row["age_seconds"] < 0:
            raise V1217ContractError("age_seconds is invalid")
        snapshot_at = _time(snapshot["market_snapshot_at"], name="market_snapshot_at")
        if available_at > snapshot_at:
            raise V1217ContractError("level is unavailable at snapshot")
        if math.ceil((snapshot_at - available_at).total_seconds()) != row["age_seconds"]:
            raise V1217ContractError("age_seconds does not match exact availability")
        if row["relative_position"] not in {"BELOW_REFERENCE", "AT_REFERENCE", "ABOVE_REFERENCE"}:
            raise V1217ContractError("relative_position is invalid")
        level_price = _decimal(row["price"], name="level.price", positive=True)
        match_price = _decimal(snapshot["set_match_reference_price"], name="set_match_reference_price", positive=True)
        expected_position = "BELOW_REFERENCE" if level_price < match_price else "ABOVE_REFERENCE" if level_price > match_price else "AT_REFERENCE"
        if row["relative_position"] != expected_position:
            raise V1217ContractError("relative_position conflicts with the reference price")
    metric_ids: set[str] = set()
    for metric in _items(body["metric_observations"], name="metric_observations"):
        row = _object(metric, {
            "metric_id", "metric_version", "timeframe", "value", "observed_at",
            "available_at", "source_ref", "evidence_digest"
        }, name="metric observation")
        metric_id = _text(row["metric_id"], name="metric_id")
        if metric_id in metric_ids:
            raise V1217ContractError("duplicate metric_id")
        metric_ids.add(metric_id)
        for key in ("metric_version", "timeframe", "source_ref"):
            _text(row[key], name=key)
        _decimal(row["value"], name="metric.value")
        observed = _time(row["observed_at"], name="metric.observed_at")
        available = _time(row["available_at"], name="metric.available_at")
        if observed > available or available > matched_at:
            raise V1217ContractError("metric is unavailable at match")
        _digest(row["evidence_digest"], name="metric.evidence_digest")
    occurrence_ids: set[str] = set()
    occurrence_by_id: dict[str, Mapping[str, Any]] = {}
    for constituent in _items(body["matched_constituents"], name="matched_constituents", nonempty=True):
        row = _object(constituent, {
            "core_set_constituent_id", "trigger_id", "trigger_version", "trigger_occurrence_id",
            "qualified_condition_id", "qualified_at", "evidence_available_at", "evidence_digest",
            "metric_ids", "reference_level_ids"
        }, name="matched constituent")
        for key in ("core_set_constituent_id", "trigger_id", "trigger_version", "qualified_condition_id"):
            _text(row[key], name=key)
        occurrence = _text(row["trigger_occurrence_id"], name="trigger_occurrence_id")
        if occurrence in occurrence_ids:
            raise V1217ContractError("duplicate trigger occurrence")
        occurrence_ids.add(occurrence)
        occurrence_by_id[occurrence] = row
        qualified_at = _time(row["qualified_at"], name="qualified_at")
        evidence_available_at = _time(row["evidence_available_at"], name="evidence_available_at")
        if qualified_at > matched_at or evidence_available_at > matched_at or evidence_available_at > qualified_at:
            raise V1217ContractError("trigger evidence/qualification chronology is invalid")
        _digest(row["evidence_digest"], name="trigger.evidence_digest")
        for field, known in (("metric_ids", metric_ids), ("reference_level_ids", level_ids)):
            values = _items(row[field], name=field)
            if any(not isinstance(value, str) for value in values):
                raise V1217ContractError(f"{field} contains a non-text identity")
            if len(values) != len(set(values)) or any(_text(value, name=field) not in known for value in values):
                raise V1217ContractError(f"{field} contains unknown or duplicate identity")
    for name in ("entry_context", "sl_context", "tp_context"):
        row = _object(body[name], {
            "set_family", "thesis_reference_policy", "thesis_reference_level_id", "origin_binding"
        }, name=name)
        if row["set_family"] != provenance["set_family"] or row["thesis_reference_policy"] not in _CONTEXT_POLICIES:
            raise V1217ContractError(f"{name} policy or family is invalid")
        level_id = row["thesis_reference_level_id"]
        binding = row["origin_binding"]
        if row["thesis_reference_policy"] == "REQUIRED" and level_id is None:
            raise V1217ContractError(f"{name} REQUIRED needs a level")
        if (level_id is None) != (binding is None) or (level_id is not None and level_id not in level_ids):
            raise V1217ContractError(f"{name} origin binding is inconsistent")
        if row["thesis_reference_policy"] == "NONE" and level_id is not None:
            raise V1217ContractError(f"{name} NONE cannot bind a level")
        if binding is not None:
            origin = _object(binding, {
                "binding_id", "role_id", "core_set_id", "core_set_constituent_id", "trigger_id",
                "trigger_version", "trigger_occurrence_id", "reference_key", "indicator_id", "timeframe", "level_id"
            }, name=f"{name}.origin_binding")
            if origin["level_id"] != level_id or origin["core_set_id"] != provenance["core_set_id"] or origin["trigger_occurrence_id"] not in occurrence_ids:
                raise V1217ContractError(f"{name} origin binding does not match situation")
            occurrence = occurrence_by_id[origin["trigger_occurrence_id"]]
            if level_id not in occurrence["reference_level_ids"]:
                raise V1217ContractError(f"{name} origin level is not referenced by its trigger")
            for field in ("core_set_constituent_id", "trigger_id", "trigger_version"):
                if origin[field] != occurrence[field]:
                    raise V1217ContractError(f"{name} origin binding does not match trigger")
            level = level_by_id[level_id]
            if origin["timeframe"] != level["timeframe"]:
                raise V1217ContractError(f"{name} origin binding timeframe does not match level")
            for key, value in origin.items():
                if value is not None:
                    _text(value, name=f"{name}.origin_binding.{key}")
    return copy.deepcopy(dict(payload))


def validate_approve_reject_v6_initial(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the Position-owned initial decision, without interpreting v5 traffic."""

    envelope = _object(payload, {"position_decision"}, name="APPROVE_REJECT v6 envelope")
    body = _object(envelope["position_decision"], {
        "contract_version", "event_variant", "event_id", "occurred_at", "position_decision_id",
        "decision_cycle_id", "set_result_id", "symbol", "decision", "direction_decision",
        "direction_policy_id", "direction_policy_version", "direction_policy_content_digest",
        "reason_code", "opportunity_checks", "construction_gates"
    }, name="APPROVE_REJECT v6 initial")
    if body["contract_version"] != 6 or body["event_variant"] != "OPPORTUNITY_DECISION" or body["construction_gates"] != "NOT_YET_EVALUATED":
        raise V1217ContractError("APPROVE_REJECT v6 version, variant or stage is invalid")
    for key in ("event_id", "position_decision_id", "decision_cycle_id", "set_result_id", "symbol", "reason_code"):
        _text(body[key], name=key)
    _time(body["occurred_at"], name="occurred_at")
    checks = _object(body["opportunity_checks"], {
        "configuration", "direction_decision", "market_context", "price_geometry", "minimum_rr"
    }, name="opportunity_checks")
    for key, value in checks.items():
        allowed = {"PASS", "FAIL", "UNAVAILABLE"} | ({"NOT_APPLICABLE"} if key == "minimum_rr" else set())
        if value not in allowed:
            raise V1217ContractError(f"opportunity_checks.{key} is invalid")
    fields = (body["direction_policy_id"], body["direction_policy_version"], body["direction_policy_content_digest"])
    if body["decision"] == "APPROVE":
        if body["direction_decision"] not in {"LONG", "SHORT"} or any(value is None for value in fields):
            raise V1217ContractError("APPROVE requires one Position side and policy")
        if any(checks[key] != "PASS" for key in ("configuration", "direction_decision", "market_context", "price_geometry")) or checks["minimum_rr"] not in {"PASS", "NOT_APPLICABLE"}:
            raise V1217ContractError("APPROVE contains a failed gate")
    elif body["decision"] == "REJECT":
        if body["direction_decision"] != "NO_TRADE":
            raise V1217ContractError("REJECT must be NO_TRADE")
        if all(value in {"PASS", "NOT_APPLICABLE"} for value in checks.values()):
            raise V1217ContractError("REJECT requires a failed or unavailable gate")
        if all(value is None for value in fields):
            if checks["configuration"] not in {"FAIL", "UNAVAILABLE"}:
                raise V1217ContractError("missing policy requires configuration failure")
        elif any(value is None for value in fields):
            raise V1217ContractError("policy identity must be jointly null or present")
    else:
        raise V1217ContractError("decision is invalid")
    if fields[0] is not None:
        _text(fields[0], name="direction_policy_id")
        _text(fields[1], name="direction_policy_version")
        _digest(fields[2], name="direction_policy_content_digest")
    try:
        validate_wire_definition("APPROVE_REJECT.v6.initial", payload, schema_document=WIRE_SCHEMA_V1217)
    except SchemaValidationError as exc:
        raise V1217ContractError(str(exc)) from exc
    return copy.deepcopy(dict(payload))


def validate_approve_reject_v6_construction(
    payload: Mapping[str, Any], *, initial_decision: Mapping[str, Any]
) -> dict[str, Any]:
    """Validate a v6 post-grant result and bind it to the original Position side.

    The unchanged construction field shape is checked by the versioned v6
    schema; no v5 traffic is accepted as v6.
    """

    initial = validate_approve_reject_v6_initial(initial_decision)["position_decision"]
    if initial["decision"] != "APPROVE":
        raise V1217ContractError("construction requires initial APPROVE")
    validated = validate_approve_reject_v6_construction_shape(payload)
    body = validated["position_construction_result"]
    for field in ("position_decision_id", "decision_cycle_id", "set_result_id", "symbol"):
        if body.get(field) != initial[field]:
            raise V1217ContractError(f"construction {field} does not match initial decision")
    if body["outcome"] == "CONSTRUCTED" and body.get("direction") != initial["direction_decision"]:
        raise V1217ContractError("construction direction differs from Position decision")
    return validated


def validate_approve_reject_v6_construction_shape(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Check v6 post-grant shape without claiming cross-message identity proof."""

    envelope = _object(payload, {"position_construction_result"}, name="APPROVE_REJECT v6 construction envelope")
    body = envelope["position_construction_result"]
    if not isinstance(body, Mapping) or body.get("contract_version") != 6 or body.get("event_variant") != "CONSTRUCTION_RESULT":
        raise V1217ContractError("construction version or variant is invalid")
    if body.get("outcome") not in {"CONSTRUCTED", "REJECT"}:
        raise V1217ContractError("construction outcome is invalid")
    definition = "APPROVE_REJECT.v6.constructed" if body["outcome"] == "CONSTRUCTED" else "APPROVE_REJECT.v6.failed"
    try:
        validate_wire_definition(definition, payload, schema_document=WIRE_SCHEMA_V1217)
    except SchemaValidationError as exc:
        raise V1217ContractError(str(exc)) from exc
    return copy.deepcopy(dict(payload))
