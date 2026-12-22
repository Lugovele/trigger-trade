"""Live Bybit Demo market source over a scripted fake client (no network)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
import logging

import pytest

from triggertrade.exchanges.bybit import BybitApiError, BybitResponse
from triggertrade.instruments.catalog import instrument_from_bybit
from triggertrade.market_data.bybit_live_source import CONTEXT_SYMBOL, FINAL_GRACE, BybitLiveMarketSource
from triggertrade.services.canonical_situation import _reaches


MINUTE = timedelta(minutes=1)
START = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
FAKE_KEY = "fake-source-key-5e21"


def _ms(value: datetime) -> int:
    return int(value.timestamp() * 1000)


def _instrument(symbol: str):
    physical = "1000PEPEUSDT" if symbol == "PEPEUSDT" else symbol
    return instrument_from_bybit(
        {
            "symbol": physical,
            "contractType": "LinearPerpetual",
            "status": "Trading",
            "quoteCoin": "USDT",
            "settleCoin": "USDT",
            "priceFilter": {"tickSize": "0.01"},
            "lotSizeFilter": {"qtyStep": "1", "minOrderQty": "1", "maxOrderQty": "1000", "minNotionalValue": "5"},
            "leverageFilter": {"minLeverage": "1", "maxLeverage": "20", "leverageStep": "0.01"},
        },
        updated_at="2026-12-22T00:00:00Z",
    )


class FakeMarket:
    """Venue with a candle for every minute up to its clock and a scripted trade tape."""

    def __init__(self, now: datetime) -> None:
        self.now = now
        self.missing: dict[str, set[datetime]] = {}
        self.kline_calls: list[tuple[str, int, int]] = []
        self.trade_calls: list[str] = []
        self.trades: dict[str, list[dict]] = {}
        self.fail = False
        self.empty_kline = False
        self.unreadable: dict[str, set[datetime]] = {}

    def linear_kline_window(self, symbol, *, start_ms, end_ms, limit):
        self.kline_calls.append((symbol, start_ms, end_ms))
        if self.fail:
            raise BybitApiError("Bybit API request failed: NETWORK_OSError")
        rows = []
        opened = datetime.fromtimestamp(start_ms / 1000, tz=UTC)
        end = datetime.fromtimestamp(end_ms / 1000, tz=UTC)
        while opened <= end and opened <= self.now and len(rows) < limit:
            if opened in self.unreadable.get(symbol, set()):
                rows.append([str(_ms(opened)), "not-a-price", "1", "1", "1", "10", "1000"])
            elif opened not in self.missing.get(symbol, set()):
                price = Decimal(100) + Decimal(int(opened.timestamp() // 60) % 7)
                rows.append([str(_ms(opened)), str(price), str(price + 1), str(price - 1), str(price), "10", "1000"])
            opened += MINUTE
        rows.reverse()
        result = {"list": [] if self.empty_kline else rows, "symbol": symbol, "category": "linear"}
        return BybitResponse(0, "OK", result, time=str(_ms(self.now)))

    def linear_recent_trades(self, symbol, *, limit):
        self.trade_calls.append(symbol)
        if self.fail:
            raise BybitApiError("Bybit API request failed: NETWORK_OSError")
        rows = sorted(self.trades.get(symbol, []), key=lambda item: -int(item["time"]))[:limit]
        return BybitResponse(0, "OK", {"list": rows}, time=str(_ms(self.now)))

    def add_trade(self, symbol: str, trade_id: str, at: datetime, price: str = "101.5") -> None:
        self.trades.setdefault(symbol, []).append(
            {"execId": trade_id, "symbol": symbol, "price": price, "size": "3", "side": "Buy", "time": str(_ms(at))}
        )


def _source(market: FakeMarket, *, coins=("SUIUSDT", "PEPEUSDT"), budget=50, history=timedelta(minutes=30),
            instruments=None, trade_limit=1000):
    return BybitLiveMarketSource(
        client=market,
        symbols=coins,
        instruments=instruments or _instrument,
        clock=lambda: market.now,
        history=history,
        retention_margin=timedelta(minutes=30),
        candle_requests_per_poll=budget,
        trade_limit=trade_limit,
    )


def _now_inside_minute(minutes: int = 0) -> datetime:
    return START + minutes * MINUTE + timedelta(seconds=20)


# Candles ------------------------------------------------------------------------------------------


def test_forming_candle_is_excluded_and_the_exact_cutoff_is_served():
    market = FakeMarket(_now_inside_minute())
    source = _source(market)

    source.poll()
    inputs = source.inputs(symbol="SUIUSDT", cutoff=START)

    assert inputs is not None
    assert inputs.candles[-1].open_time + MINUTE == START
    assert len(inputs.candles) == 30
    assert inputs.companion_candles[CONTEXT_SYMBOL][-1].close_time == START
    assert _reaches(inputs, START)
    assert source.inputs(symbol="SUIUSDT", cutoff=START + MINUTE) is None
    assert source.inputs(symbol="SUIUSDT", cutoff=START + timedelta(seconds=30)) is None
    assert source.inputs(symbol="SUIUSDT", cutoff=START.replace(tzinfo=None)) is None


def test_physical_symbols_are_requested_and_logical_names_are_kept():
    market = FakeMarket(_now_inside_minute())
    source = _source(market)

    source.poll()

    assert {call[0] for call in market.kline_calls} == {"SUIUSDT", "1000PEPEUSDT", "BTCUSDT"}
    assert source.physical_symbols == frozenset({"SUIUSDT", "1000PEPEUSDT", "BTCUSDT"})
    inputs = source.inputs(symbol="PEPEUSDT", cutoff=START)
    assert inputs.candles[-1].symbol == "PEPEUSDT"
    assert inputs.instrument.symbol == "1000PEPEUSDT"


def test_past_cutoff_is_served_from_history_while_later_candles_are_stored():
    market = FakeMarket(_now_inside_minute())
    source = _source(market)
    source.poll()
    market.now = _now_inside_minute(10)
    source.poll()

    past = START + 3 * MINUTE
    inputs = source.inputs(symbol="SUIUSDT", cutoff=past)

    assert inputs is not None
    assert inputs.candles[-1].close_time == past
    assert inputs.companion_candles[CONTEXT_SYMBOL][-1].close_time == past
    assert _reaches(inputs, past)
    assert source.inputs(symbol="SUIUSDT", cutoff=START + 10 * MINUTE) is not None


def test_venue_absent_minute_is_left_out_and_refresh_fetches_it_again():
    market = FakeMarket(_now_inside_minute(5))
    gap = START - 4 * MINUTE
    market.missing["SUIUSDT"] = {gap}
    source = _source(market)

    source.poll()

    inputs = source.inputs(symbol="SUIUSDT", cutoff=START + 5 * MINUTE)
    assert inputs is not None and gap not in {candle.open_time for candle in inputs.candles}
    assert source.inputs(symbol="SUIUSDT", cutoff=gap) is not None
    assert source.counters()["SUIUSDT"]["candle_gaps"] == 1
    calls = len(market.kline_calls)
    source.poll()
    assert len([call for call in market.kline_calls[calls:] if call[0] == "SUIUSDT"]) == 0

    market.missing.clear()
    source.refresh(symbol="SUIUSDT", cutoff=START + 5 * MINUTE)
    inputs = source.inputs(symbol="SUIUSDT", cutoff=START + 5 * MINUTE)
    assert inputs is not None and gap in {candle.open_time for candle in inputs.candles}


def test_one_absent_minute_ten_days_back_does_not_hide_the_symbol_for_a_month():
    market = FakeMarket(_now_inside_minute())
    market.missing["SUIUSDT"] = {START - timedelta(days=10)}
    market.missing["BTCUSDT"] = {START - timedelta(days=10, minutes=7)}
    source = _source(market, budget=200, history=timedelta(days=11))

    polls = 0
    while source.inputs(symbol="SUIUSDT", cutoff=START) is None and polls < 40:
        source.poll()
        polls += 1

    inputs = source.inputs(symbol="SUIUSDT", cutoff=START)
    assert inputs is not None
    assert source.counters()["SUIUSDT"]["candle_gaps"] == 1
    assert inputs.candles[-1].close_time == START
    assert START - timedelta(days=10) not in {candle.open_time for candle in inputs.candles}


def test_last_minute_before_the_cutoff_is_never_skipped():
    market = FakeMarket(_now_inside_minute(5))
    market.missing["SUIUSDT"] = {START - MINUTE}
    source = _source(market)

    source.poll()

    assert source.inputs(symbol="SUIUSDT", cutoff=START) is None


def test_btc_gap_hides_every_coin_at_that_cutoff():
    market = FakeMarket(_now_inside_minute())
    market.missing["BTCUSDT"] = {START - MINUTE}
    source = _source(market)

    source.poll()

    assert source.inputs(symbol="SUIUSDT", cutoff=START) is None
    assert source.counters()["SUIUSDT"]["cutoffs_missing"] == 1


def test_backfill_is_spread_over_several_polls():
    market = FakeMarket(_now_inside_minute())
    source = _source(market, budget=2, history=timedelta(days=2))

    polls = 0
    while source.inputs(symbol="SUIUSDT", cutoff=START) is None and polls < 50:
        before = len(market.kline_calls)
        source.poll()
        polls += 1
        assert len(market.kline_calls) - before <= 2

    assert source.inputs(symbol="SUIUSDT", cutoff=START) is not None
    assert polls > 3
    assert all(end - start <= 999 * 60_000 for _, start, end in market.kline_calls)


def test_empty_kline_answer_is_asked_again_not_written_off():
    market = FakeMarket(_now_inside_minute())
    market.empty_kline = True
    source = _source(market)
    source.poll()
    assert source.counters()["SUIUSDT"].get("candle_gaps", 0) == 0

    market.empty_kline = False
    source.poll()
    assert source.inputs(symbol="SUIUSDT", cutoff=START) is not None


# Trade tape ---------------------------------------------------------------------------------------


def _tape_market() -> FakeMarket:
    market = FakeMarket(START - 7 * MINUTE)
    for index in range(10):
        market.add_trade("SUIUSDT", f"t{index}", START - 8 * MINUTE + index * timedelta(seconds=5))
    return market


def test_continuous_tape_gives_trade_pages_and_a_last_price():
    market = _tape_market()
    source = _source(market)
    source.poll()
    for minute in range(7):
        market.now = START - (6 - minute) * MINUTE + timedelta(seconds=1)
        market.add_trade("SUIUSDT", f"m{minute}", market.now - timedelta(milliseconds=500), price=f"10{minute}.5")
        source.poll()
    market.now = START + FINAL_GRACE + timedelta(seconds=1)
    source.poll()

    inputs = source.inputs(symbol="SUIUSDT", cutoff=START)

    assert inputs is not None and len(inputs.raw_trades_pages) == 1
    response = inputs.raw_trades_pages[0]["market_data_response"]
    assert response["symbol"] == "SUIUSDT"
    trades = response["selection_results"][0]["payload"]["RAW_TRADES"]["data"]
    assert {item["trade_id"] for item in trades} == {"m1", "m2", "m3", "m4", "m5"}
    price = source.last_traded_price(symbol="SUIUSDT", cutoff=START)
    assert price is not None
    assert source.counters()["SUIUSDT"].get("tape_gaps", 0) == 0


def test_window_is_incomplete_until_a_response_after_the_cutoff_arrives():
    market = _tape_market()
    source = _source(market)
    source.poll()
    market.now = START - timedelta(seconds=1)
    market.add_trade("SUIUSDT", "late", START - timedelta(seconds=2))
    source.poll()

    market.now = _now_inside_minute()
    # Candles arrive, but the tape was not polled after the cutoff yet: build inputs from candles only.
    source._poll_tape = lambda symbol: None  # type: ignore[method-assign]
    source.poll()
    inputs = source.inputs(symbol="SUIUSDT", cutoff=START)

    assert inputs is not None and inputs.raw_trades_pages == ()
    assert source.last_traded_price(symbol="SUIUSDT", cutoff=START) is None


def test_tape_gap_keeps_the_candles_and_drops_only_the_trades():
    market = _tape_market()
    source = _source(market, trade_limit=3)
    source.poll()
    # More new trades than one page holds: no overlap with what was seen before.
    for index in range(6):
        market.add_trade("SUIUSDT", f"burst{index}", START - 3 * MINUTE + index * timedelta(seconds=1))
    market.now = _now_inside_minute()
    source.poll()

    inputs = source.inputs(symbol="SUIUSDT", cutoff=START)

    assert source.counters()["SUIUSDT"]["tape_gaps"] == 1
    assert inputs is not None
    assert inputs.raw_trades_pages == ()
    assert _reaches(inputs, START)
    assert len(inputs.candles) == 30
    assert source.last_traded_price(symbol="SUIUSDT", cutoff=START) is None


def test_tape_window_after_a_gap_becomes_complete_again():
    market = _tape_market()
    source = _source(market, trade_limit=3)
    source.poll()
    for index in range(6):
        market.add_trade("SUIUSDT", f"burst{index}", START - 7 * MINUTE + index * timedelta(seconds=1))
    market.now = START - 6 * MINUTE
    source.poll()
    for minute in range(7):
        market.now = START - (5 - minute) * MINUTE
        market.add_trade("SUIUSDT", f"q{minute}", market.now - timedelta(seconds=1))
        source.poll()

    assert source.counters()["SUIUSDT"]["tape_gaps"] == 1
    assert len(source.inputs(symbol="SUIUSDT", cutoff=START).raw_trades_pages) == 1


# Coverage and robustness --------------------------------------------------------------------------


def test_disabled_coins_and_btc_are_served():
    market = FakeMarket(_now_inside_minute())
    source = _source(market, coins=("SUIUSDT", "AVAXUSDT"))
    source.poll()

    for symbol in ("SUIUSDT", "AVAXUSDT", "BTCUSDT"):
        inputs = source.inputs(symbol=symbol, cutoff=START)
        assert inputs is not None, symbol
    assert source.inputs(symbol="BTCUSDT", cutoff=START).raw_trades_pages == ()
    assert source.inputs(symbol="DOGEUSDT", cutoff=START) is None
    assert set(source.symbols) == {"SUIUSDT", "AVAXUSDT", "BTCUSDT"}
    assert "BTCUSDT" not in market.trade_calls


def test_missing_instrument_gives_none():
    market = FakeMarket(_now_inside_minute())
    source = _source(market, instruments=lambda symbol: None if symbol == "BTCUSDT" else _instrument(symbol))
    source.poll()

    assert source.inputs(symbol="SUIUSDT", cutoff=START) is None


def test_source_never_raises(caplog):
    market = FakeMarket(_now_inside_minute())
    market.fail = True

    def broken_instruments(symbol):
        raise RuntimeError(f"instrument {FAKE_KEY}")

    source = _source(market, instruments=broken_instruments)
    source.poll()
    source.refresh(symbol="SUIUSDT", cutoff=START)
    source.refresh(symbol="SUIUSDT", cutoff=START + timedelta(seconds=3))
    assert source.inputs(symbol="SUIUSDT", cutoff=START) is None
    assert source.last_traded_price(symbol="SUIUSDT", cutoff=START) is None

    market.fail = False
    source.poll()
    assert source.inputs(symbol="SUIUSDT", cutoff=START) is None
    assert source.counters()["SUIUSDT"]["candle_failures"] >= 1
    assert FAKE_KEY not in caplog.text
    assert "Traceback" not in caplog.text


def test_counters_count_each_cutoff_once():
    market = FakeMarket(_now_inside_minute())
    source = _source(market)
    source.poll()

    for _ in range(3):
        source.inputs(symbol="SUIUSDT", cutoff=START)
        source.inputs(symbol="SUIUSDT", cutoff=START + MINUTE)

    counters = source.counters()["SUIUSDT"]
    assert counters["cutoffs_served"] == 1
    assert counters["cutoffs_missing"] == 1


@pytest.mark.parametrize("level", [logging.DEBUG])
def test_poll_logs_only_failure_types(level, caplog):
    market = FakeMarket(_now_inside_minute())

    def leaky(symbol, *, start_ms, end_ms, limit):
        raise BybitApiError(f"secret {FAKE_KEY}")

    market.linear_kline_window = leaky  # type: ignore[method-assign]
    caplog.set_level(level)
    _source(market).poll()

    assert "BybitApiError" in caplog.text
    assert FAKE_KEY not in caplog.text


def test_unreadable_row_proves_no_minute_absent():
    market = FakeMarket(_now_inside_minute(5))
    market.unreadable["SUIUSDT"] = {START - 4 * MINUTE}
    source = _source(market)

    source.poll()

    assert source.inputs(symbol="SUIUSDT", cutoff=START + 5 * MINUTE) is None
    assert source.counters()["SUIUSDT"]["candle_rows_rejected"] >= 1
    assert source.counters()["SUIUSDT"].get("candle_gaps", 0) == 0


def test_refresh_keeps_older_absent_marks_outside_the_window_it_asks_for():
    market = FakeMarket(_now_inside_minute(5))
    old, recent = START - 20 * MINUTE, START - 2 * MINUTE
    market.missing["SUIUSDT"] = {old, recent}
    source = _source(market)
    source.poll()
    cutoff = START + 5 * MINUTE
    assert source.inputs(symbol="SUIUSDT", cutoff=cutoff) is not None

    calls = len(market.kline_calls)
    source.refresh(symbol="SUIUSDT", cutoff=cutoff)

    asked = [call for call in market.kline_calls[calls:] if call[0] == "SUIUSDT"]
    assert len(asked) == 1 and asked[0][1] == _ms(recent)
    # The answer reaches past the missing minute, so it proves that minute absent again at once,
    # and the older mark outside the asked window was never cleared.
    assert source.inputs(symbol="SUIUSDT", cutoff=cutoff) is not None


def test_candle_is_served_only_once_the_publication_grace_has_passed():
    market = FakeMarket(START + FINAL_GRACE - timedelta(milliseconds=1))
    source = _source(market)
    source.poll()
    assert source.inputs(symbol="SUIUSDT", cutoff=START) is None

    market.now = START + FINAL_GRACE
    source.poll()
    assert source.completed("SUIUSDT", START) is not None


def test_tape_window_is_complete_only_once_the_publication_grace_has_passed():
    market = _tape_market()
    source = _source(market)
    source.poll()
    for minute in range(7):
        market.now = START - (6 - minute) * MINUTE + timedelta(seconds=1)
        market.add_trade("SUIUSDT", f"m{minute}", market.now - timedelta(milliseconds=500))
        source.poll()

    market.now = START + timedelta(milliseconds=1)
    source.poll()
    market.now = START + FINAL_GRACE - timedelta(milliseconds=1)
    source.poll()
    assert source.last_traded_price(symbol="SUIUSDT", cutoff=START) is None

    market.now = START + FINAL_GRACE
    source.poll()
    assert source.last_traded_price(symbol="SUIUSDT", cutoff=START) is not None
