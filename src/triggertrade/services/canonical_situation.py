"""Evaluate one coin at one completed cutoff with the rules of the pinned Set version."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
import logging
import re
from typing import Any, Protocol

from triggertrade.backtest.models import HistoricalCandle
from triggertrade.canonical_json import canonical_json_digest
from triggertrade.instruments.catalog import FuturesInstrument
from triggertrade.persistence.postgres_research_set_registry import ResearchSetVersion
from triggertrade.research_v1_historical_handoff import produce_research_v1_historical_market_handoff
from triggertrade.research_v1_historical_sets import (
    _configuration_binding as set_configuration_binding,
    resolve_research_v1_historical_set,
)
from triggertrade.research_v1_historical_triggers import (
    evaluate_research_v1_historical_triggers,
    produce_research_v1_historical_metric,
)
from triggertrade.services.canonical_execution import describe_failure
from triggertrade.set_engine.cancellation import F013PredicateObservation, F013PredicateStatus
from triggertrade.set_engine.formulas import TriggerResult
from triggertrade.set_engine.handler import SetResolutionRequest
from triggertrade.set_scope import SetFormationEpoch
from triggertrade.trigger_sets.contracts import RuleDefinition


_LOGGER = logging.getLogger(__name__)
_MINUTE = timedelta(minutes=1)
_PENDING_METRIC = "BTC_CONTEXT_SCORE"


class SituationConfigurationError(ValueError):
    """Raised when the Set version does not declare what the chain needs."""


@dataclass(frozen=True)
class MarketInputs:
    candles: Sequence[HistoricalCandle]
    instrument: FuturesInstrument
    companion_candles: Mapping[str, Sequence[HistoricalCandle]]
    companion_instruments: Mapping[str, FuturesInstrument]
    raw_trades_pages: Sequence[Mapping[str, Any]]


class MarketInputSource(Protocol):
    """Completed market facts up to the cutoff; None when they are not available."""

    def inputs(self, *, symbol: str, cutoff: datetime) -> MarketInputs | None: ...

    def last_traded_price(self, *, symbol: str, cutoff: datetime) -> Mapping[str, Any] | None: ...


@dataclass(frozen=True)
class Situation:
    symbol: str
    cutoff: datetime
    # Value of the formation trigger that the declared reset predicate reads.
    formation_predicate: TriggerResult
    evidence_digest: str
    # Present only for a match with complete handoff facts; its epoch is a placeholder.
    request: SetResolutionRequest | None = None
    reason_code: str | None = None

    def request_for(self, epoch: SetFormationEpoch) -> SetResolutionRequest:
        if self.request is None:
            raise SituationConfigurationError("a situation without a match has no resolution request")
        return replace(self.request, formation_epoch=epoch)


class SituationEvaluator:
    """Reads market facts only; it has no access to the bot database."""

    def __init__(
        self, *, research_set: ResearchSetVersion, trigger_rules: Sequence[RuleDefinition], market: MarketInputSource
    ) -> None:
        by_key = {(rule.rule_id, rule.version): rule for rule in trigger_rules}
        self._set = research_set
        self._rules = tuple(by_key[(item.trigger_id, item.trigger_version)] for item in research_set.trigger_members)
        self._market = market
        self._roles = {item.trigger_id: item.role for item in research_set.trigger_members}
        if list(self._roles.values()).count("SET_RESET_PREDICATE") != 1:
            raise SituationConfigurationError(f"{research_set.set_version} must declare one reset predicate")
        self._pending = _pending_conditions(research_set)

    @property
    def set_id(self) -> str:
        return self._set.set_id

    @property
    def set_version(self) -> str:
        return self._set.set_version

    def evaluate(self, *, symbol: str, cutoff: datetime) -> Situation:
        """Never raises for missing market facts: they cannot match and cannot re-arm."""

        try:
            return self._evaluate(symbol=symbol, cutoff=cutoff)
        except ValueError as exc:
            _LOGGER.warning("situation is unavailable for %s at %s: %s", symbol, cutoff, describe_failure(exc))
            return _unavailable(symbol, cutoff, str(exc))
        except Exception as exc:  # noqa: BLE001 - a failing market source is missing data, not a blocked loop.
            _LOGGER.warning("situation is unavailable for %s at %s: %s", symbol, cutoff, describe_failure(exc))
            return _unavailable(symbol, cutoff, "MARKET_SOURCE_FAILED")

    def _evaluate(self, *, symbol: str, cutoff: datetime) -> Situation:
        inputs = self._market.inputs(symbol=symbol, cutoff=cutoff)
        if inputs is None:
            return _unavailable(symbol, cutoff, "MARKET_INPUTS_UNAVAILABLE")
        market = {
            "candles": inputs.candles,
            "symbol": symbol,
            "observed_at": cutoff,
            "instrument_metadata": inputs.instrument,
            "companion_candles": inputs.companion_candles,
            "companion_instrument_metadata": inputs.companion_instruments,
            "raw_trades_pages": inputs.raw_trades_pages,
        }
        # The reset predicate needs no classifier, so the cheap rules are evaluated first.
        common = {
            item.trigger_id: item
            for item in evaluate_research_v1_historical_triggers(
                rules=tuple(rule for rule in self._rules if self._roles[rule.rule_id] in _COMMON_ROLES),
                trigger_set_id=self._set.set_id,
                trigger_set_version=self._set.set_version,
                **market,
            )
        }
        reset = next(item for key, item in common.items() if self._roles[key] == "SET_RESET_PREDICATE")
        if reset.output_state == "UNAVAILABLE" or reset.metric_value == "UNAVAILABLE":
            predicate = TriggerResult.UNAVAILABLE
        else:
            predicate = TriggerResult.FALSE if reset.condition_result else TriggerResult.TRUE
        situation = Situation(
            symbol=symbol, cutoff=cutoff, formation_predicate=predicate, evidence_digest=reset.evidence_digest
        )
        formation = [item for key, item in common.items() if self._roles[key] == "SET_FORMATION_PREDICATE"]
        if not all(item.condition_result for item in formation):
            return situation
        resolution = resolve_research_v1_historical_set(
            research_set=self._set, trigger_rules=self._rules, **market
        )
        if resolution.status != "MATCHED" or resolution.request is None:
            return replace(situation, reason_code=resolution.reason_code)
        return self._with_handoff(situation, inputs, resolution)

    def _with_handoff(self, situation: Situation, inputs: MarketInputs, resolution) -> Situation:
        try:
            price = self._market.last_traded_price(symbol=situation.symbol, cutoff=situation.cutoff)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("last traded price is not read for %s: %s", situation.symbol, describe_failure(exc))
            price = None
        if price is None:
            return replace(situation, reason_code="LAST_TRADED_PRICE_UNAVAILABLE")
        try:
            handoff = produce_research_v1_historical_market_handoff(
                research_set=self._set,
                set_resolution=resolution,
                candles=inputs.candles,
                symbol=situation.symbol,
                instrument_metadata=inputs.instrument,
                last_traded_price_responses=(price,),
            )
        except ValueError as exc:
            # A match without handoff facts is not published, so it does not use up the situation.
            _LOGGER.warning("handoff facts are unavailable for %s: %s", situation.symbol, describe_failure(exc))
            return replace(situation, reason_code=str(exc))
        source = resolution.request
        direction = resolution.direction
        request = SetResolutionRequest(
            formation_epoch=source.formation_epoch,
            direction_scope=source.direction_scope,
            formation_result=source.formation_result,
            evaluation_event_ids=source.evaluation_event_ids,
            source_evidence_digest=source.source_evidence_digest,
            handoff_facts=handoff.facts,
            classifier_inputs=source.classifier_inputs,
            generic_branches=source.generic_branches,
            frozen_condition={**resolution.frozen_condition, "conditions": [self._pending[direction]]},
        )
        return replace(situation, request=request)

    def refresh(self, *, symbol: str, cutoff: datetime) -> None:
        """Ask the market source again for the data of exactly this cutoff, when it can do that."""

        refresh = getattr(self._market, "refresh", None)
        if refresh is None:
            return
        try:
            refresh(symbol=symbol, cutoff=cutoff)
        except Exception as exc:  # noqa: BLE001 - a failed request leaves the data missing.
            _LOGGER.warning("market data request failed for %s at %s: %s", symbol, cutoff, describe_failure(exc))

    def pending_observations(
        self, *, symbol: str, cutoff: datetime, condition_ids: Sequence[str]
    ) -> tuple[F013PredicateObservation, ...] | None:
        """Value of the frozen condition of a pending entry at this cutoff.

        None whenever the value cannot be computed from complete data of this cutoff: the data is
        late, a candle inside the window is missing, the history is too short, or the computation
        fails (v1.2.20 section 4). Missing data never stands for a changed condition, so it never
        cancels a placed order; a newer value is never used in its place.
        """

        try:
            inputs = self._market.inputs(symbol=symbol, cutoff=cutoff)
            if inputs is None or not _reaches(inputs, cutoff):
                return None
            value = produce_research_v1_historical_metric(
                metric_ref=_PENDING_METRIC,
                rule=self._rules[0],
                candles=inputs.candles,
                symbol=symbol,
                observed_at=cutoff,
                instrument_metadata=inputs.instrument,
                companion_candles=inputs.companion_candles,
                companion_instrument_metadata=inputs.companion_instruments,
                raw_trades_pages=inputs.raw_trades_pages,
            )
        except Exception as exc:  # noqa: BLE001 - any failure leaves the value missing.
            _LOGGER.warning(
                "pending condition is not computed for %s at %s: %s", symbol, cutoff, describe_failure(exc)
            )
            return None
        if value is None or value.status != "AVAILABLE":
            _LOGGER.warning(
                "pending condition is not computed for %s at %s: %s",
                symbol,
                cutoff,
                getattr(value, "reason_code", None),
            )
            return None
        return tuple(
            F013PredicateObservation(
                condition_id=condition_id,
                status=F013PredicateStatus.AVAILABLE,
                observed_value=value.value,
                evidence_digest=value.evidence_digest,
                evidence_effective_at=_time(cutoff),
            )
            for condition_id in condition_ids
        )


def _reaches(inputs: MarketInputs, cutoff: datetime) -> bool:
    """The last completed 1m candle of the coin and of every companion is the one ending at the cutoff."""

    series = (inputs.candles, *inputs.companion_candles.values())
    # Exactly that candle: a newer one would be facts after the cutoff (P16).
    return all(candles and candles[-1].open_time + _MINUTE == cutoff for candles in series)


_COMMON_ROLES = frozenset({"SET_FORMATION_PREDICATE", "SET_RESET_PREDICATE"})
_CONDITION = re.compile(
    r"- direction: (?P<direction>\w+)\s+metric: (?P<metric>\w+)\s+operator: (?P<operator>\w+)\s+"
    r"value: '(?P<value>-?[0-9.]+)'"
)


def _pending_conditions(research_set: ResearchSetVersion) -> dict[str, dict[str, Any]]:
    """Read the pending-entry condition that the Set version itself declares."""

    _, found, section = research_set.source_yaml_excerpt.partition("pending_frozen_condition:")
    conditions = {
        item["direction"]: {
            "condition_id": f"{research_set.set_version}:{item['metric']}:{item['direction']}",
            "metric": item["metric"],
            "operator": item["operator"],
            "threshold": item["value"],
            "required": True,
        }
        for item in _CONDITION.finditer(section.partition("unavailable_policy:")[0])
    }
    if (
        not found
        or set(conditions) != {"LONG", "SHORT"}
        or any(item["metric"] != _PENDING_METRIC for item in conditions.values())
    ):
        raise SituationConfigurationError(f"{research_set.set_version} has no supported pending condition")
    return conditions


def _unavailable(symbol: str, cutoff: datetime, reason: str) -> Situation:
    return Situation(
        symbol=symbol,
        cutoff=cutoff,
        formation_predicate=TriggerResult.UNAVAILABLE,
        evidence_digest=canonical_json_digest({"symbol": symbol, "cutoff": _time(cutoff), "reason": reason}),
        reason_code=reason,
    )


def _time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


__all__ = [
    "MarketInputSource",
    "MarketInputs",
    "Situation",
    "SituationConfigurationError",
    "SituationEvaluator",
    "set_configuration_binding",
]
