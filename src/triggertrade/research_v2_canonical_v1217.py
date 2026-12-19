"""Future Research V2 v1.2.17 decision orchestration; no replay or strategy.

Historical J3–J7 runners continue to use their original versioned path.
This composes canonical Set situation, Position, and Portfolio decisions and
never calculates a trade price in research code.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from triggertrade.canonical_json import canonical_json_digest
from triggertrade.portfolio_grants import PortfolioGrantEvaluation, PortfolioGrantPolicy, PortfolioGrantStatus, evaluate_portfolio_grant
from triggertrade.portfolio_state import PortfolioState
from triggertrade.position_rules.v1217 import (
    PositionDirectionPolicy,
    PositionV1217Construction,
    PositionV1217Opportunity,
    construct_position_v1217,
    evaluate_position_v1217,
)
from triggertrade.rules.trading import TradingRulesVersion
from triggertrade.set_engine.situation_v1217 import (
    SetSituationV1217Request,
    SetSituationV1217Result,
    resolve_set_situation_v1217,
)


@dataclass(frozen=True)
class ResearchV1217DecisionResult:
    status: str
    situation: SetSituationV1217Result
    opportunity: PositionV1217Opportunity | None
    grant: PortfolioGrantEvaluation | None
    construction: PositionV1217Construction | None


def evaluate_research_v1217_decision(
    *,
    situation_request: SetSituationV1217Request,
    position_rules: TradingRulesVersion,
    direction_policy: PositionDirectionPolicy | None,
    portfolio_state: PortfolioState,
    portfolio_policy: PortfolioGrantPolicy,
    venue_facts: Mapping[str, Any],
    observed_at: str,
) -> ResearchV1217DecisionResult:
    """Run bounded *decision* stages; fill simulation/accounting are separate."""

    situation = resolve_set_situation_v1217(situation_request)
    if situation.handoff is None:
        return ResearchV1217DecisionResult("NO_SITUATION", situation, None, None, None)
    opportunity = evaluate_position_v1217(
        market_handoff=situation.handoff,
        rules_version=position_rules,
        occurred_at=observed_at,
        direction_policy=direction_policy,
    )
    if opportunity.evaluation.decision != "APPROVE":
        return ResearchV1217DecisionResult("NO_TRADE", situation, opportunity, None, None)
    identity = canonical_json_digest({
        "methodology": "v1.2.17",
        "decision_cycle_id": situation.decision_cycle_id,
        "position_decision_id": opportunity.evaluation.position_decision_id,
    })
    grant = evaluate_portfolio_grant(
        grant_decision_id=f"grant-decision-v1217-{identity[:32]}",
        capital_grant_id=f"grant-v1217-{identity[32:]}",
        approved_decision=opportunity.initial_decision,
        portfolio_state=portfolio_state,
        policy=portfolio_policy,
        venue_facts=venue_facts,
        as_of=observed_at,
        allow_v1217=True,
    )
    if grant.status is not PortfolioGrantStatus.ALLOWED or grant.capital_grant is None:
        return ResearchV1217DecisionResult("PORTFOLIO_REJECT", situation, opportunity, grant, None)
    construction = construct_position_v1217(
        opportunity=opportunity,
        rules_version=position_rules,
        capital_grant=grant.capital_grant.to_payload(),
        event_id=f"construction-event-v1217-{identity[:32]}",
        occurred_at=observed_at,
        construction_result_id=f"construction-v1217-{identity[32:]}",
        position_plan_id=f"plan-v1217-{identity[:32]}",
        tranche_id=f"tranche-v1217-{identity[32:]}",
        order_spec_id=f"order-spec-v1217-{identity[:32]}",
    )
    return ResearchV1217DecisionResult(
        "CONSTRUCTED" if construction.order_spec is not None else "CONSTRUCTION_REJECT",
        situation, opportunity, grant, construction,
    )
