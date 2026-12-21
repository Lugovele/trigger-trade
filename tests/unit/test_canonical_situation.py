from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from triggertrade.backtest.models import HistoricalCandle
from triggertrade.services.canonical_situation import MarketInputs, SituationEvaluator
from triggertrade.services.research_backtest_execution import (
    _load_certified_research_sets,
    _load_certified_trigger_rules,
)
from triggertrade.set_engine import TriggerResult


CUTOFF = datetime(2026, 9, 21, 9, 0, tzinfo=UTC)
RULES = _load_certified_trigger_rules()
SETS = _load_certified_research_sets()


class _Market:
    def __init__(self, closes: tuple[str, ...] | None) -> None:
        self._closes = closes

    def inputs(self, *, symbol: str, cutoff: datetime) -> MarketInputs | None:
        if self._closes is None:
            return None
        first = cutoff - timedelta(minutes=len(self._closes))
        previous = (self._closes[0], *self._closes)
        candles = tuple(
            HistoricalCandle(
                symbol=symbol, category="linear", timeframe="1m",
                open_time=first + timedelta(minutes=index), close_time=first + timedelta(minutes=index + 1),
                open=Decimal(opened), high=max(Decimal(opened), Decimal(close)),
                low=min(Decimal(opened), Decimal(close)), close=Decimal(close),
                volume=Decimal("10"), turnover=Decimal("1000"), completed=True,
            )
            for index, (opened, close) in enumerate(zip(previous, self._closes))
        )
        return MarketInputs(candles, None, {}, {}, ())

    def last_traded_price(self, *, symbol: str, cutoff: datetime):
        return None


@pytest.mark.parametrize(
    ("set_version", "reset_rule"), [("SET-R-001-V1", "TR-R-029"), ("SET-R-001-V2", "TR-R-030")]
)
def test_reset_is_read_from_the_rule_that_the_set_version_declares(set_version, reset_rule):
    research_set = SETS[set_version]
    (declared,) = (item.trigger_id for item in research_set.trigger_members if item.role == "SET_RESET_PREDICATE")
    assert declared == reset_rule

    def predicate(closes):
        evaluator = SituationEvaluator(research_set=research_set, trigger_rules=RULES, market=_Market(closes))
        return evaluator.evaluate(symbol="SOLUSDT", cutoff=CUTOFF).formation_predicate

    # A quiet market ends the situation; missing facts never do.
    assert predicate(("100",) * 10) is TriggerResult.FALSE
    assert predicate(None) is TriggerResult.UNAVAILABLE
    assert predicate((*("100",) * 9, "110")) is not TriggerResult.FALSE
