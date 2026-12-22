"""Live market input source of the canonical chain over Bybit Demo public REST data.

It mirrors the replay source (`CapturedWeek`): `inputs(symbol, cutoff)` returns completed 1m
candles of the coin and of BTC up to the cutoff, the instruments, and the trade tape of
[cutoff - 5m, cutoff); `last_traded_price` and `refresh` complete the `MarketInputSource` use.

- Candles: about 32 days of completed, gap-checked 1m candles per symbol, backfilled over several
  `poll()` calls and then fetched incrementally. The forming candle is excluded by venue time.
- Past cutoffs (R2): the stored series is cut at the cutoff, so a backlog cutoff is served from
  history; a gap in the history at that cutoff gives None.
- Trade tape: `/v5/market/recent-trade` polled each cycle; continuity is proved by overlapping
  trade ids. A window is complete only when one continuous stretch started before the window and a
  response with venue time after the cutoff arrived.
- Tape gaps never hide candles (R1): with an incomplete tape `inputs` returns the candles with
  `raw_trades_pages=()`.
- Never raises; failures are logged by type and place only.
"""

from __future__ import annotations

import bisect
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
import functools
import logging
from typing import Any

from triggertrade.backtest.models import HistoricalCandle
from triggertrade.instruments.catalog import FuturesInstrument
from triggertrade.market_data import raw_trades
from triggertrade.market_data.raw_trades import RawTradeRecord, instrument_symbol_for_logical_symbol
from triggertrade.services.canonical_execution import describe_failure
from triggertrade.services.canonical_situation import MarketInputs


_LOGGER = logging.getLogger(__name__)
_MINUTE = timedelta(minutes=1)
_MAX_WINDOW_MINUTES = 1000
CONTEXT_SYMBOL = "BTCUSDT"
FLOW_WINDOW = timedelta(minutes=5)
TRADE_SOURCE_REVISION = "bybit_demo_v5_rest_recent_trade_v1"
TRADE_SOURCE_ENDPOINT = "bybit-demo:/v5/market/recent-trade"
# A completed minute the venue did not return is treated as absent only after this grace time,
# so a candle that is published a little late is requested again rather than written off.
_ABSENT_GRACE = timedelta(minutes=1)
# Publication grace: a candle, or the trades of a window, count as final only once the venue clock
# is this far past their close, so the last trade or the last update of a candle is not missed.
# A technical constant, not a trading rule; the Stage A smoke check measures it against the venue.
FINAL_GRACE = timedelta(seconds=5)


@dataclass
class _Segment:
    """All trades with time in (after, until] are known."""

    after: datetime
    until: datetime


class _Series:
    def __init__(self) -> None:
        self.by_open: dict[datetime, HistoricalCandle] = {}
        self.absent: set[datetime] = set()
        self._opens: list[datetime] = []
        self._candles: list[HistoricalCandle] = []
        self._dirty = False

    def put(self, candle: HistoricalCandle) -> None:
        if candle.open_time not in self.by_open:
            self._dirty = True
        self.by_open[candle.open_time] = candle
        self.absent.discard(candle.open_time)

    def prune(self, before: datetime) -> None:
        old = [key for key in self.by_open if key < before]
        for key in old:
            del self.by_open[key]
        self.absent = {key for key in self.absent if key >= before}
        if old:
            self._dirty = True

    def sorted(self) -> tuple[list[datetime], list[HistoricalCandle]]:
        if self._dirty:
            self._opens = sorted(self.by_open)
            self._candles = [self.by_open[key] for key in self._opens]
            self._dirty = False
        return self._opens, self._candles

    def missing_ranges(self, first: datetime, last: datetime) -> list[tuple[datetime, datetime]]:
        """Missing (not stored, not absent) minutes in [first, last] as inclusive ranges, oldest first."""

        if last < first:
            return []
        opens, _ = self.sorted()
        result: list[tuple[datetime, datetime]] = []
        expected = first
        start = bisect.bisect_left(opens, first)
        stop = bisect.bisect_right(opens, last)
        for value in opens[start:stop]:
            if value > expected:
                result.extend(self._without_absent(expected, value - _MINUTE))
            expected = value + _MINUTE
        if expected <= last:
            result.extend(self._without_absent(expected, last))
        return result

    def _without_absent(self, first: datetime, last: datetime) -> list[tuple[datetime, datetime]]:
        if not self.absent:
            return [(first, last)]
        marks = sorted(item for item in self.absent if first <= item <= last)
        if not marks:
            return [(first, last)]
        result = []
        cursor = first
        for mark in marks:
            if mark > cursor:
                result.append((cursor, mark - _MINUTE))
            cursor = mark + _MINUTE
        if cursor <= last:
            result.append((cursor, last))
        return result


class _Tape:
    def __init__(self) -> None:
        self.records: dict[str, RawTradeRecord] = {}
        self.segments: list[_Segment] = []
        self.open_segment: _Segment | None = None

    def window_complete(self, start: datetime, cutoff: datetime) -> bool:
        return any(item.after < start and item.until >= cutoff + FINAL_GRACE for item in self.segments)

    def in_window(self, start: datetime, end: datetime) -> tuple[RawTradeRecord, ...]:
        return tuple(
            sorted(
                (item for item in self.records.values() if start <= item.executed_at < end),
                key=lambda item: (item.executed_at, item.trade_id),
            )
        )

    def prune(self, before: datetime, *, keep: int) -> None:
        # The newest `keep` trades stay even when old, so a quiet market still shows overlap.
        newest = sorted(self.records.values(), key=lambda item: (item.executed_at, item.trade_id))[-keep:]
        kept = {item.trade_id for item in newest}
        for key in [key for key, item in self.records.items() if item.executed_at <= before and key not in kept]:
            del self.records[key]
        for segment in self.segments:
            segment.after = max(segment.after, before)
        self.segments = [item for item in self.segments if item.until > item.after]
        if self.open_segment is not None and self.open_segment not in self.segments:
            self.open_segment = None


class _LazyPage(Sequence):
    """Trades are turned into a response only when a rule asks for them."""

    def __init__(self, load: Callable[[], Mapping[str, Any]]) -> None:
        self._load = functools.cache(load)

    def __len__(self) -> int:
        return 1

    def __getitem__(self, index):  # noqa: ANN001 - Sequence protocol
        return (self._load(),)[index]


class BybitLiveMarketSource:
    """Market input source for `SituationEvaluator` over live Bybit Demo public data.

    `poll()` is called by the launcher once per cycle, outside units of work: it advances the
    candle store (newest data first, then a bounded slice of the backfill) and polls the trade
    tape of every coin. `inputs`, `last_traded_price` and `counters` are pure reads of memory;
    `refresh` makes at most one candle request per symbol.
    """

    def __init__(
        self,
        *,
        client: Any,
        symbols: Iterable[str],
        instruments: Callable[[str], FuturesInstrument | None],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        history: timedelta = timedelta(days=32),
        retention_margin: timedelta = timedelta(days=1),
        candle_requests_per_poll: int = 12,
        trade_retention: timedelta = timedelta(minutes=30),
        trade_limit: int = 1000,
    ) -> None:
        self._client = client
        coins = tuple(dict.fromkeys(item.strip().upper() for item in symbols))
        self._coins = coins
        self._all = tuple(dict.fromkeys((*coins, CONTEXT_SYMBOL)))
        self._physical = {symbol: instrument_symbol_for_logical_symbol(symbol) for symbol in self._all}
        self._instruments = instruments
        self._clock = clock
        self._history = history
        self._retention = history + retention_margin
        self._budget = candle_requests_per_poll
        self._trade_retention = trade_retention
        self._trade_limit = trade_limit
        self._series = {symbol: _Series() for symbol in self._all}
        self._tapes = {symbol: _Tape() for symbol in coins}
        self._counters: dict[str, Counter[str]] = {symbol: Counter() for symbol in self._all}
        self._counted: dict[tuple[str, str], datetime] = {}
        self._backfill_turn = 0

    @property
    def symbols(self) -> tuple[str, ...]:
        """Every served symbol: the configured coins and BTC."""

        return self._all

    @property
    def physical_symbols(self) -> frozenset[str]:
        """Physical symbols the client allowlist must contain."""

        return frozenset(self._physical.values())

    # Cycle work -------------------------------------------------------------------------------

    def poll(self) -> None:
        """Advance candles and trade tapes. Never raises."""

        try:
            budget = self._budget
            now = self._clock()
            last = _floor_minute(now) - _MINUTE
            first = last - self._retention + _MINUTE
            for symbol in self._all:
                self._series[symbol].prune(first)
            # Newest data first: a cutoff that just closed matters more than old history.
            for symbol in self._all:
                if budget <= 0:
                    break
                ranges = self._series[symbol].missing_ranges(first, last)
                if ranges and ranges[-1][1] == last:
                    self._fetch_window(symbol, ranges[-1])
                    budget -= 1
            for symbol in self._coins:
                self._poll_tape(symbol)
            # Then a bounded slice of the backfill, round robin over symbols.
            for _ in range(len(self._all)):
                if budget <= 0:
                    break
                symbol = self._all[self._backfill_turn % len(self._all)]
                self._backfill_turn += 1
                ranges = self._series[symbol].missing_ranges(first, last)
                while ranges and budget > 0:
                    self._fetch_window(symbol, ranges.pop())
                    budget -= 1
        except Exception as exc:  # noqa: BLE001 - the next cycle tries again.
            _LOGGER.warning("market poll failed: %s", describe_failure(exc))

    def refresh(self, *, symbol: str, cutoff: datetime) -> None:
        """Ask again for the candles of exactly this cutoff. Past trades cannot be restored."""

        try:
            cutoff = cutoff.astimezone(UTC)
            if cutoff != _floor_minute(cutoff):
                return
            for name in dict.fromkeys((symbol.strip().upper(), CONTEXT_SYMBOL)):
                series = self._series.get(name)
                if series is None:
                    continue
                last = cutoff - _MINUTE
                first = cutoff - self._history
                # The newest run of minutes not stored, counting proven-absent ones as unknown again;
                # only the marks inside the window actually asked for are cleared.
                absent, series.absent = series.absent, set()
                ranges = series.missing_ranges(first, last)
                series.absent = absent
                if ranges:
                    window_first, window_last = ranges[-1]
                    window_first = max(window_first, window_last - (_MAX_WINDOW_MINUTES - 1) * _MINUTE)
                    series.absent = {item for item in absent if not window_first <= item <= window_last}
                    self._fetch_window(name, (window_first, window_last))
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("market refresh failed for %s: %s", symbol, describe_failure(exc))

    # MarketInputSource ------------------------------------------------------------------------

    def inputs(self, *, symbol: str, cutoff: datetime) -> MarketInputs | None:
        try:
            return self._inputs(symbol.strip().upper(), cutoff)
        except Exception as exc:  # noqa: BLE001 - missing data, never a stopped loop.
            _LOGGER.warning("market inputs failed for %s: %s", symbol, describe_failure(exc))
            return None

    def _inputs(self, symbol: str, cutoff: datetime) -> MarketInputs | None:
        if symbol not in self._series or cutoff.tzinfo is None:
            return None
        cutoff = cutoff.astimezone(UTC)
        candles = self.completed(symbol, cutoff)
        context = self.completed(CONTEXT_SYMBOL, cutoff)
        instrument = self._instruments(symbol)
        context_instrument = self._instruments(CONTEXT_SYMBOL)
        if candles is None or context is None or instrument is None or context_instrument is None:
            self._count_once(symbol, "cutoffs_missing", cutoff)
            return None
        self._count_once(symbol, "cutoffs_served", cutoff)
        tape = self._tapes.get(symbol)
        start = cutoff - FLOW_WINDOW
        if tape is not None and tape.window_complete(start, cutoff):
            pages: Sequence[Mapping[str, Any]] = _LazyPage(lambda: self._trade_response(symbol, cutoff))
        else:
            self._count_once(symbol, "tape_windows_incomplete", cutoff)
            pages = ()
        return MarketInputs(
            candles=candles,
            instrument=instrument,
            companion_candles={CONTEXT_SYMBOL: context},
            companion_instruments={CONTEXT_SYMBOL: context_instrument},
            raw_trades_pages=pages,
        )

    def last_traded_price(self, *, symbol: str, cutoff: datetime) -> Mapping[str, Any] | None:
        try:
            symbol = symbol.strip().upper()
            tape = self._tapes.get(symbol)
            cutoff = cutoff.astimezone(UTC)
            start = cutoff - FLOW_WINDOW
            if tape is None or not tape.window_complete(start, cutoff):
                return None
            key = f"bybit-demo-price-{symbol}-{cutoff:%Y%m%dT%H%M%S}"
            result = raw_trades.build_last_traded_price_response_from_raw_trades(
                logical_symbol=symbol,
                records=tape.in_window(start, cutoff),
                as_of=cutoff,
                request_id=key,
                response_id=f"{key}-response",
                selection_id=f"{key}-selection",
                source_snapshot_id=f"{key}-snapshot",
                source_endpoint=TRADE_SOURCE_ENDPOINT,
            )
            return result.response_payload if result.available else None
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("last traded price failed for %s: %s", symbol, describe_failure(exc))
            return None

    def completed(self, symbol: str, cutoff: datetime) -> tuple[HistoricalCandle, ...] | None:
        """The stored history of `history` length ending exactly at the cutoff, or None.

        Every minute of the window must be known: stored, or proven absent at the venue (the venue
        answered after the minute closed and did not return it). A proven-absent minute is left out,
        as in the captured research data, and each metric applies its own continuity rule; a minute
        not yet asked for, or the last minute before the cutoff, is never skipped.
        """

        series = self._series.get(symbol)
        if series is None or cutoff != _floor_minute(cutoff):
            return None
        first = cutoff - self._history
        opens, candles = series.sorted()
        low = bisect.bisect_left(opens, first)
        high = bisect.bisect_left(opens, cutoff)
        needed = int(self._history / _MINUTE)
        if high <= low or opens[high - 1] != cutoff - _MINUTE:
            return None
        # Stored and absent minutes never overlap (`put` clears the mark), so the count is exact.
        absent = sum(1 for minute in series.absent if first <= minute < cutoff) if high - low != needed else 0
        if high - low + absent != needed:
            return None
        return tuple(candles[low:high])

    def counters(self) -> dict[str, dict[str, int]]:
        """Per-symbol heartbeat counters: symbols, reason codes and counts only."""

        return {symbol: dict(values) for symbol, values in self._counters.items()}

    # Candles ----------------------------------------------------------------------------------

    def _fetch_window(self, symbol: str, missing: tuple[datetime, datetime]) -> None:
        first, last = missing
        first = max(first, last - (_MAX_WINDOW_MINUTES - 1) * _MINUTE)
        # The request reaches past the missing run, up to a full window or the current minute, so
        # an answer for a run the venue really lacks still holds neighbouring candles: an empty
        # answer proves nothing, and a short run would otherwise stay unknown for ever.
        ask_until = max(last, min(first + (_MAX_WINDOW_MINUTES - 1) * _MINUTE, _floor_minute(self._clock())))
        counters = self._counters[symbol]
        counters["candle_requests"] += 1
        try:
            response = self._client.linear_kline_window(
                self._physical[symbol],
                start_ms=_ms(first),
                end_ms=_ms(ask_until),
                limit=_MAX_WINDOW_MINUTES,
            )
            venue_now = _venue_time(response)
            if venue_now is None:
                counters["candle_failures"] += 1
                return
            series = self._series[symbol]
            rows = response.result.get("list") or []
            if not rows:
                # An empty answer proves nothing about single minutes; ask again later.
                counters["candle_empty_responses"] += 1
                return
            returned: set[datetime] = set()
            rejected = False
            for row in rows:
                candle = _candle(symbol, row)
                if candle is None:
                    counters["candle_rows_rejected"] += 1
                    rejected = True
                    continue
                # The forming candle, and one closed less than the grace ago, are excluded by venue
                # time; such a minute stays unknown and is asked for again.
                if candle.close_time + FINAL_GRACE > venue_now or not first <= candle.open_time <= last:
                    continue
                series.put(candle)
                returned.add(candle.open_time)
            if rejected:
                # A row that could not be read may be any minute: nothing in this answer is proven absent.
                return
            minute = first
            while minute <= last:
                if minute not in returned and minute not in series.by_open:
                    if minute + _MINUTE <= venue_now - _ABSENT_GRACE and minute not in series.absent:
                        series.absent.add(minute)
                        counters["candle_gaps"] += 1
                minute += _MINUTE
        except Exception as exc:  # noqa: BLE001
            counters["candle_failures"] += 1
            _LOGGER.warning("candle request failed for %s: %s", symbol, describe_failure(exc))

    # Trades -----------------------------------------------------------------------------------

    def _poll_tape(self, symbol: str) -> None:
        tape = self._tapes[symbol]
        counters = self._counters[symbol]
        counters["tape_requests"] += 1
        try:
            response = self._client.linear_recent_trades(self._physical[symbol], limit=self._trade_limit)
            venue_now = _venue_time(response)
            records = [self._trade(symbol, row) for row in response.result.get("list") or []]
        except Exception as exc:  # noqa: BLE001 - a failed poll proves nothing; overlap decides later.
            counters["tape_failures"] += 1
            _LOGGER.warning("trade tape request failed for %s: %s", symbol, describe_failure(exc))
            return
        if venue_now is None or not records or any(item is None for item in records):
            counters["tape_failures"] += 1
            self._break_tape(tape, counters)
            return
        oldest = min(item.executed_at for item in records)
        overlap = any(item.trade_id in tape.records for item in records)
        if tape.open_segment is not None and overlap:
            tape.open_segment.until = max(tape.open_segment.until, venue_now)
        else:
            self._break_tape(tape, counters)
            # Trades at the oldest millisecond may be cut off by the page limit.
            tape.open_segment = _Segment(after=oldest, until=venue_now)
            tape.segments.append(tape.open_segment)
        for item in records:
            tape.records.setdefault(item.trade_id, item)
        tape.prune(venue_now - self._trade_retention, keep=self._trade_limit)

    def _break_tape(self, tape: _Tape, counters: Counter[str]) -> None:
        if tape.open_segment is not None:
            counters["tape_gaps"] += 1
        tape.open_segment = None

    def _trade(self, symbol: str, row: Mapping[str, Any]) -> RawTradeRecord | None:
        try:
            price = Decimal(str(row["price"]))
            size = Decimal(str(row["size"]))
            return RawTradeRecord(
                venue="BYBIT",
                logical_symbol=symbol,
                instrument_symbol=self._physical[symbol],
                trade_id=str(row["execId"]),
                executed_at=_from_ms(int(str(row["time"]))),
                taker_side=str(row["side"]),
                price=price,
                quantity_base=size,
                notional_quote=price * size,
                source_endpoint=TRADE_SOURCE_ENDPOINT,
                source_revision=TRADE_SOURCE_REVISION,
            )
        except (KeyError, TypeError, ValueError, InvalidOperation):
            return None

    def _trade_response(self, symbol: str, cutoff: datetime) -> Mapping[str, Any]:
        start = cutoff - FLOW_WINDOW
        key = f"bybit-demo-flow-{symbol}-{cutoff:%Y%m%dT%H%M%S}"
        return raw_trades.build_raw_trades_response(
            logical_symbol=symbol,
            records=self._tapes[symbol].in_window(start, cutoff),
            range_from=start,
            range_to=cutoff,
            request_id=key,
            response_id=f"{key}-response",
            selection_id=f"{key}-selection",
            source_snapshot_id=f"{key}-snapshot",
            source_endpoint=TRADE_SOURCE_ENDPOINT,
        )

    def _count_once(self, symbol: str, name: str, cutoff: datetime) -> None:
        if self._counted.get((symbol, name)) != cutoff:
            self._counted[(symbol, name)] = cutoff
            self._counters[symbol][name] += 1


def _candle(symbol: str, row: Any) -> HistoricalCandle | None:
    try:
        opened = _from_ms(int(str(row[0])))
        values = [Decimal(str(item)) for item in row[1:7]]
    except (IndexError, TypeError, ValueError, InvalidOperation):
        return None
    if len(values) != 6 or not all(item.is_finite() for item in values) or opened != _floor_minute(opened):
        return None
    open_, high, low, close, volume, turnover = values
    return HistoricalCandle(
        symbol=symbol,
        category="linear",
        timeframe="1m",
        open_time=opened,
        close_time=opened + _MINUTE,
        open=open_,
        high=high,
        low=low,
        close=close,
        volume=volume,
        turnover=turnover,
        completed=True,
    )


def _venue_time(response: Any) -> datetime | None:
    try:
        value = int(str(response.time))
    except (TypeError, ValueError, AttributeError):
        return None
    return _from_ms(value) if value > 0 else None


def _from_ms(value: int) -> datetime:
    seconds, millis = divmod(value, 1000)
    return datetime.fromtimestamp(seconds, tz=UTC) + timedelta(milliseconds=millis)


def _ms(value: datetime) -> int:
    return int(value.timestamp()) * 1000 + value.microsecond // 1000


def _floor_minute(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(second=0, microsecond=0)


__all__ = ["CONTEXT_SYMBOL", "FLOW_WINDOW", "BybitLiveMarketSource"]
