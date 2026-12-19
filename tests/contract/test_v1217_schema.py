"""Versioned v1.2.17 schema remains aligned with its executable copy."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from triggertrade.contracts._v1217_wire_schema import WIRE_SCHEMA_V1217
from triggertrade.contracts.schema_validator import SchemaValidationError, validate_wire_definition
from triggertrade.contracts.v1217 import V1217ContractError, parse_v1217_contract, validate_approve_reject_v6_initial
from tests.unit.test_v1217_situation_position import _handoff
from tests.unit.test_v1217_situation_position import NOW, _rules
from triggertrade.position_rules.v1217 import evaluate_position_v1217


def test_v1217_schema_matches_versioned_published_json():
    path = Path("docs/trading-methodology/schemas/v1.2.17/wire.schema.json")
    assert json.loads(path.read_text(encoding="utf-8")) == WIRE_SCHEMA_V1217


def test_v5_schema_is_side_free_and_rejects_wrong_version():
    handoff = _handoff()
    validate_wire_definition("MARKET_HANDOFF.v5", handoff, schema_document=WIRE_SCHEMA_V1217)
    assert parse_v1217_contract("MARKET_HANDOFF", handoff).version == 5
    handoff["market_handoff"]["snapshot"]["direction"] = "LONG"
    with pytest.raises(SchemaValidationError):
        validate_wire_definition("MARKET_HANDOFF.v5", handoff, schema_document=WIRE_SCHEMA_V1217)
    handoff["market_handoff"].pop("snapshot")
    with pytest.raises(SchemaValidationError):
        validate_wire_definition("MARKET_HANDOFF.v5", handoff, schema_document=WIRE_SCHEMA_V1217)


def test_v6_initial_schema_has_no_set_direction_gate():
    decision = evaluate_position_v1217(
        market_handoff=_handoff(), rules_version=_rules(), occurred_at=NOW,
        direction_policy=None,
    ).initial_decision
    validate_wire_definition("APPROVE_REJECT.v6.initial", decision, schema_document=WIRE_SCHEMA_V1217)
    decision["position_decision"]["opportunity_checks"]["set_direction"] = "PASS"
    with pytest.raises(SchemaValidationError):
        validate_wire_definition("APPROVE_REJECT.v6.initial", decision, schema_document=WIRE_SCHEMA_V1217)
    with pytest.raises(V1217ContractError):
        validate_approve_reject_v6_initial(decision)
