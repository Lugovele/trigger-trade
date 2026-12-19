"""Pure Position-owned v1.2.17 initial trade decision.

No default direction policy is installed. Legacy v4 opportunity handling is
unchanged; callers must explicitly use this entry point for v5 situations.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol
import re
import copy

from triggertrade.canonical_json import canonical_json_digest
from triggertrade.contracts.v1217 import (
    validate_approve_reject_v6_construction,
    validate_approve_reject_v6_initial,
    validate_market_handoff_v5,
)
from triggertrade.rules.trading import StopLossMode, TakeProfitMode, TradingRulesVersion
from triggertrade.position_config_pins import position_rules_content_digest

from .formulas import (
    PositionOpportunityEvaluation,
    PositionPriceResult,
    PositionResultStatus,
    ReferenceLevel,
    _available_levels,
    _check_passes,
    _dynamic_entry,
    _gross_risk_reward,
    _minimum_rr_status,
    _positive_decimal,
    _price_geometry,
    _stop_result,
    _take_profit_result,
    _stop_loss_mode,
)


@dataclass(frozen=True)
class DirectionPolicyDecision:
    direction: str
    supporting_condition_ids: tuple[str, ...]
    reason_code: str


class PositionDirectionPolicy(Protocol):
    policy_id: str
    version: str
    content_digest: str

    def decide(self, handoff: Mapping[str, Any]) -> DirectionPolicyDecision: ...


@dataclass(frozen=True)
class PositionV1217Opportunity:
    evaluation: PositionOpportunityEvaluation
    initial_decision: dict[str, Any]
    market_handoff: dict[str, Any]
    position_config_hash: str


@dataclass(frozen=True)
class PositionV1217Construction:
    status: str
    construction_result: dict[str, Any]
    order_spec: dict[str, Any] | None
    sizing: dict[str, Any]
    economics: dict[str, Any]


def position_decision_identity_v1217(
    *, market_handoff: Mapping[str, Any], rules_version: TradingRulesVersion,
    direction_policy_digest: str | None,
) -> str:
    """Stable ID available before durable configuration pinning."""

    handoff = validate_market_handoff_v5(market_handoff)["market_handoff"]
    identity = canonical_json_digest({
        "methodology": "v1.2.17", "cycle": handoff["decision_cycle_id"],
        "set_result": handoff["set_result_id"], "position_config": position_rules_content_digest(rules_version),
        "direction_policy_digest": direction_policy_digest,
    })
    return f"position-decision-v1217-{identity[:32]}"


def valid_direction_policy_v1217(
    policy: PositionDirectionPolicy | None, rules_version: TradingRulesVersion,
) -> PositionDirectionPolicy | None:
    """Require explicit identity binding in the selected Position configuration."""

    if policy is None:
        return None
    metadata = rules_version.draft.metadata or {}
    if (
        not isinstance(getattr(policy, "policy_id", None), str)
        or not getattr(policy, "policy_id", "")
        or not isinstance(getattr(policy, "version", None), str)
        or not getattr(policy, "version", "")
        or not isinstance(getattr(policy, "content_digest", None), str)
        or re.fullmatch(r"[0-9a-f]{64}", getattr(policy, "content_digest", "")) is None
        or metadata.get("v1217_direction_policy_id") != policy.policy_id
        or metadata.get("v1217_direction_policy_version") != policy.version
        or metadata.get("v1217_direction_policy_content_digest") != policy.content_digest
    ):
        return None
    return policy


def _phase_levels(context: Mapping[str, Any], levels: tuple[ReferenceLevel, ...]) -> tuple[ReferenceLevel, ...]:
    policy = context["thesis_reference_policy"]
    level_id = context["thesis_reference_level_id"]
    if policy == "REQUIRED":
        return tuple(level for level in levels if level.level_id == level_id)
    return levels


def _price_for_context(
    *,
    context: Mapping[str, Any],
    levels: tuple[ReferenceLevel, ...],
    calculate,
) -> PositionPriceResult:
    policy = context["thesis_reference_policy"]
    level_id = context["thesis_reference_level_id"]
    if policy == "PREFERRED" and level_id is not None:
        preferred = calculate(tuple(level for level in levels if level.level_id == level_id))
        if preferred.usable:
            return preferred
        # A valid bound reference may fall back only before a calculation
        # candidate is selected. Rounding, width and post-selection failures
        # are terminal under the frozen Position formulas.
        preselection_reasons = {
            "F-008": {"NO_ELIGIBLE_REFERENCE", "ATR_DISTANCE_OUT_OF_RANGE"},
            "F-006": {"NO_ELIGIBLE_REFERENCE"},
            "F-007": {"NO_ELIGIBLE_REFERENCE"},
            "F-009": {"NO_ELIGIBLE_REFERENCE"},
            "F-010": {"NO_ELIGIBLE_REFERENCE", "ATR_DISTANCE_OUT_OF_RANGE", "TARGET_TOO_FAR"},
        }
        if preferred.reason_code not in preselection_reasons.get(preferred.formula_id, set()):
            return preferred
        return calculate(tuple(level for level in levels if level.level_id != level_id))
    return calculate(_phase_levels(context, levels))


def evaluate_position_v1217(
    *,
    market_handoff: Mapping[str, Any],
    rules_version: TradingRulesVersion,
    occurred_at: str,
    direction_policy: PositionDirectionPolicy | None,
) -> PositionV1217Opportunity:
    """Decide side and initial prices from v5 evidence, then emit v6 initial.

    The caller must have pinned ``rules_version`` durably before publishing the
    returned decision. This pure function cannot create a grant or an order.
    """

    validated_handoff = validate_market_handoff_v5(market_handoff)
    handoff = validated_handoff["market_handoff"]
    cycle_id = handoff["decision_cycle_id"]
    set_result_id = handoff["set_result_id"]
    symbol = handoff["symbol"]
    direction_policy = valid_direction_policy_v1217(direction_policy, rules_version)
    policy_digest = None if direction_policy is None else direction_policy.content_digest
    identity = canonical_json_digest({
        "methodology": "v1.2.17", "cycle": cycle_id,
        "set_result": set_result_id, "position_config": position_rules_content_digest(rules_version),
        "direction_policy_digest": policy_digest,
    })
    position_decision_id = position_decision_identity_v1217(
        market_handoff=validated_handoff,
        rules_version=rules_version,
        direction_policy_digest=policy_digest,
    )
    empty = PositionPriceResult("NOT_EVALUATED", PositionResultStatus.UNAVAILABLE, "NO_TRADE")
    direction = "NO_TRADE"
    reason = "DIRECTION_POLICY_UNAVAILABLE"
    checks = {
        "configuration": "PASS",
        "direction_decision": "UNAVAILABLE",
        "market_context": "UNAVAILABLE",
        "price_geometry": "UNAVAILABLE",
        "minimum_rr": "UNAVAILABLE",
    }
    entry = stop = take_profit = empty
    gross_rr = None
    support: tuple[str, ...] = ()
    considered_side: str | None = None
    expires = handoff["situation_validity"]["expires_at"]
    if direction_policy is None:
        checks["configuration"] = "UNAVAILABLE"
    elif datetime.fromisoformat(occurred_at.replace("Z", "+00:00")) < datetime.fromisoformat(handoff["snapshot"]["matched_at"].replace("Z", "+00:00")):
        reason = "DECISION_BEFORE_MATCH"
        checks["market_context"] = "FAIL"
    elif expires is not None and datetime.fromisoformat(expires.replace("Z", "+00:00")) <= datetime.fromisoformat(occurred_at.replace("Z", "+00:00")):
        reason = "SITUATION_EXPIRED"
        checks["market_context"] = "FAIL"
    else:
        try:
            selected = direction_policy.decide(copy.deepcopy(handoff))
        except Exception:
            selected = DirectionPolicyDecision("NO_TRADE", (), "DIRECTION_POLICY_ERROR")
        if not isinstance(selected, DirectionPolicyDecision):
            selected = DirectionPolicyDecision("NO_TRADE", (), "DIRECTION_POLICY_INVALID_RESULT")
        known = {row["qualified_condition_id"] for row in handoff["matched_constituents"]}
        if selected.direction not in {"LONG", "SHORT", "NO_TRADE"}:
            reason = "DIRECTION_POLICY_INVALID_RESULT"
            checks["direction_decision"] = "FAIL"
        elif selected.direction == "NO_TRADE":
            reason = selected.reason_code or "NO_SIDE_SUPPORTED_SETUP"
            checks["direction_decision"] = "FAIL"
        elif not isinstance(selected.supporting_condition_ids, tuple) or not selected.supporting_condition_ids or any(not isinstance(item, str) or item not in known for item in selected.supporting_condition_ids):
            reason = "SIDE_SUPPORT_NOT_QUALIFIED"
            checks["direction_decision"] = "FAIL"
        else:
            direction = selected.direction
            considered_side = direction
            support = selected.supporting_condition_ids
            checks["direction_decision"] = "PASS"
            snapshot = handoff["snapshot"]
            levels = _available_levels(handoff["reference_geometry"]["levels"], matched_at=snapshot["matched_at"])
            reference = _positive_decimal(snapshot["set_match_reference_price"], field="set_match_reference_price")
            atr = _positive_decimal(handoff["volatility"]["atr_15m"], field="atr_15m")
            tick = _positive_decimal(handoff["instrument"]["tick_size"], field="tick_size")
            checks["market_context"] = "PASS" if levels else "UNAVAILABLE"
            entry = _price_for_context(
                context=handoff["entry_context"], levels=levels,
                calculate=lambda candidates: _dynamic_entry(direction=direction, reference_price=reference, atr=atr, tick=tick, levels=candidates),
            )
            if handoff["entry_context"]["thesis_reference_policy"] == "REQUIRED" and (
                entry.reference is None or entry.reference.level_id != handoff["entry_context"]["thesis_reference_level_id"]
            ):
                entry = PositionPriceResult("F-008", PositionResultStatus.UNAVAILABLE, "BOUND_ENTRY_REFERENCE_NOT_USED")
            stop = _price_for_context(
                context=handoff["sl_context"], levels=levels,
                calculate=lambda candidates: _stop_result(direction=direction, entry=entry, atr=atr, tick=tick, levels=candidates, rules_version=rules_version),
            )
            take_profit = _price_for_context(
                context=handoff["tp_context"], levels=levels,
                calculate=lambda candidates: _take_profit_result(direction=direction, entry=entry, atr=atr, tick=tick, levels=candidates, rules_version=rules_version),
            )
            if _stop_loss_mode(rules_version) is StopLossMode.DYNAMIC and handoff["sl_context"]["thesis_reference_policy"] == "REQUIRED" and (
                stop.reference is None or stop.reference.level_id != handoff["sl_context"]["thesis_reference_level_id"]
            ):
                stop = PositionPriceResult("F-009", PositionResultStatus.UNAVAILABLE, "BOUND_SL_REFERENCE_NOT_USED")
            if rules_version.draft.take_profit_mode is TakeProfitMode.DYNAMIC and handoff["tp_context"]["thesis_reference_policy"] == "REQUIRED" and (
                take_profit.reference is None or take_profit.reference.level_id != handoff["tp_context"]["thesis_reference_level_id"]
            ):
                take_profit = PositionPriceResult("F-010", PositionResultStatus.UNAVAILABLE, "BOUND_TP_REFERENCE_NOT_USED")
            checks["price_geometry"] = _price_geometry(direction=direction, entry=entry, stop=stop, take_profit=take_profit)
            gross_rr = _gross_risk_reward(direction=direction, entry=entry, stop=stop, take_profit=take_profit)
            checks["minimum_rr"] = _minimum_rr_status(gross_rr, rules_version=rules_version)
            reason = "APPROVED" if all(_check_passes(key, value) for key, value in checks.items()) else "PRICE_OR_RISK_GATE_FAILED"
    approved = reason == "APPROVED"
    if not approved:
        direction = "NO_TRADE"
    evaluation = PositionOpportunityEvaluation(
        position_decision_id=position_decision_id,
        decision_cycle_id=cycle_id,
        set_result_id=set_result_id,
        symbol=symbol,
        direction=direction,
        decision="APPROVE" if approved else "REJECT",
        reason_code=reason,
        opportunity_checks=checks,
        entry=entry,
        stop=stop,
        take_profit=take_profit,
        gross_risk_reward=gross_rr,
        report={
            "methodology": "v1.2.17",
            "market_handoff_digest": canonical_json_digest(validated_handoff),
            "supporting_condition_ids": list(support),
            "considered_side": considered_side,
        },
    )
    decision = {
        "position_decision": {
            "contract_version": 6,
            "event_variant": "OPPORTUNITY_DECISION",
            "event_id": f"position-opportunity-v1217-{identity[32:]}",
            "occurred_at": occurred_at,
            "position_decision_id": position_decision_id,
            "decision_cycle_id": cycle_id,
            "set_result_id": set_result_id,
            "symbol": symbol,
            "decision": evaluation.decision,
            "direction_decision": direction,
            "direction_policy_id": None if direction_policy is None else direction_policy.policy_id,
            "direction_policy_version": None if direction_policy is None else direction_policy.version,
            "direction_policy_content_digest": policy_digest,
            "reason_code": reason,
            "opportunity_checks": checks,
            "construction_gates": "NOT_YET_EVALUATED",
        }
    }
    return PositionV1217Opportunity(evaluation, validate_approve_reject_v6_initial(decision), validated_handoff, position_rules_content_digest(rules_version))


def construct_position_v1217(
    *,
    opportunity: PositionV1217Opportunity,
    rules_version: TradingRulesVersion,
    capital_grant: Mapping[str, Any],
    event_id: str,
    occurred_at: str,
    construction_result_id: str,
    position_plan_id: str,
    tranche_id: str,
    order_spec_id: str,
) -> PositionV1217Construction:
    """Use canonical Position sizing/economics; package a v6 confirmation.

    This pure composition creates no hold, authorization, durable state or
    exchange order. Its caller must have pinned the same Position config.
    """

    from .construction import PositionConstructionCommand, evaluate_position_construction
    from .handler import _rules_version_payload

    initial = validate_approve_reject_v6_initial(opportunity.initial_decision)
    if initial["position_decision"]["decision"] != "APPROVE":
        raise ValueError("NO_TRADE cannot enter post-grant construction")
    if opportunity.position_config_hash != position_rules_content_digest(rules_version):
        raise ValueError("Position configuration differs from initial decision")
    if canonical_json_digest(validate_market_handoff_v5(opportunity.market_handoff)) != opportunity.evaluation.report["market_handoff_digest"]:
        raise ValueError("Market handoff differs from initial decision")
    state = {
        "position_opportunity_state": {
            "decision": initial["position_decision"],
            "evaluation": opportunity.evaluation.to_payload()["position_opportunity"],
            "source_contracts": {"market_handoff": opportunity.market_handoff},
            "source_configuration": {"version": rules_version.version, "rules_version": _rules_version_payload(rules_version)},
        }
    }
    result = evaluate_position_construction(PositionConstructionCommand(
        event_id=event_id,
        occurred_at=occurred_at,
        construction_result_id=construction_result_id,
        position_plan_id=position_plan_id,
        tranche_id=tranche_id,
        order_spec_id=order_spec_id,
        capital_grant=capital_grant,
        position_opportunity_state=state,
    ), allow_v1217=True)
    confirmation = result.construction_result.to_payload()
    confirmation["position_construction_result"]["contract_version"] = 6
    validated = validate_approve_reject_v6_construction(confirmation, initial_decision=initial)
    spec = None if result.order_spec is None else result.order_spec.to_payload()
    if spec is not None:
        if spec["order_spec"]["direction"] != initial["position_decision"]["direction_decision"]:
            raise ValueError("Order Spec direction differs from Position decision")
        from triggertrade.order_specs import validate_order_spec_for_construction

        validate_order_spec_for_construction(
            construction_result=validated, order_spec=spec, allow_v1217=True,
        )
    return PositionV1217Construction(result.status.value, validated, spec, result.sizing, result.economics)
