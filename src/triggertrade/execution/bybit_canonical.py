"""Stage A (observe-only) canonical ports over the Bybit Demo account.

`BybitCanonicalPort` implements `CanonicalExecutionPort` and `AccountFactsPort` over a
`ReadOnlyBybitReader`, which has no create or cancel method. In Stage A:

- `submit_entry` answers `REJECTED("CREATES_NOT_ENABLED")` without a network call;
- `cancel_entry` is a logged no-op;
- `observe` never answers ABSENT and never carries an acceptance proof;
- no port method raises: a failed read is a missing fact (`None` or UNKNOWN).

Failures are logged by type and place only (`describe_failure`): an exchange error may carry
private data, so no exception text, response body or traceback is ever logged.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
import logging
import math
import time
from typing import Any

from triggertrade.exchanges.bybit import BybitDemoReadClient, BybitResponse
from triggertrade.execution.canonical_port import (
    AccountExposure,
    AccountSnapshot,
    EntryOrder,
    EntryStatus,
    ExecutionRole,
    HardExecutionFacts,
    OrderExecution,
    OrderObservation,
    OrderPresence,
    SubmitOutcome,
    SubmitResult,
)
from triggertrade.instruments.catalog import FuturesInstrument, catalog_hash, instrument_from_bybit, with_catalog_hash
from triggertrade.market_data.raw_trades import instrument_symbol_for_logical_symbol
from triggertrade.services.canonical_execution import describe_failure


_LOGGER = logging.getLogger(__name__)

STAGE_A_PROFILE_VERSION = "BYBIT_DEMO_STAGE_A_READ_ONLY_V1"
CREATES_NOT_ENABLED = "CREATES_NOT_ENABLED"
INSTRUMENT_SOURCE = "bybit_demo_v5_instruments_info_linear"
_ZERO = Decimal("0")
_MAX_PAGES = 20
_LOG_WINDOW = timedelta(days=7)
_MAX_WALLET_HISTORY = timedelta(days=30)
_OPEN_STATUSES = frozenset({"New", "PartiallyFilled", "Untriggered"})
_STATUS = {
    "New": EntryStatus.WORKING,
    "PartiallyFilled": EntryStatus.WORKING,
    "Untriggered": EntryStatus.WORKING,
    "Filled": EntryStatus.FILLED,
    "Cancelled": EntryStatus.CANCELLED,
    "PartiallyFilledCanceled": EntryStatus.CANCELLED,
    "Deactivated": EntryStatus.CANCELLED,
    "Rejected": EntryStatus.REJECTED,
}


@dataclass(frozen=True)
class _Pages:
    items: tuple[Mapping[str, Any], ...]
    venue_times_ms: tuple[int | None, ...]
    # False when the cursor did not end within the page budget or repeated itself.
    finished: bool


# Reader ---------------------------------------------------------------------------------------


class ReadOnlyBybitReader:
    """Read-only facade over the demo read client. It has no create or cancel method.

    Methods raise on failure (the port turns every failure into a missing fact).
    """

    def __init__(self, client: BybitDemoReadClient, *, max_pages: int = _MAX_PAGES) -> None:
        if not isinstance(client, BybitDemoReadClient):
            raise TypeError("ReadOnlyBybitReader needs a BybitDemoReadClient")
        self._client = client
        self._max_pages = max_pages

    def server_time(self) -> BybitResponse:
        return self._client.server_time()

    def instrument(self, physical_symbol: str) -> tuple[Mapping[str, Any] | None, int | None]:
        response = self._client.linear_instrument_metadata(physical_symbol)
        for item in response.result.get("list") or []:
            if str(item.get("symbol", "")).upper() == physical_symbol.upper():
                return item, venue_time_ms(response)
        return None, venue_time_ms(response)

    def account_info(self) -> BybitResponse:
        return self._client.account_info()

    def api_key_info(self) -> BybitResponse:
        return self._client.api_key_info()

    def symbol_positions(self, physical_symbol: str) -> BybitResponse:
        return self._client.linear_position_list(physical_symbol)

    def all_positions(self) -> _Pages:
        return self._paged(lambda cursor: self._client.linear_positions_page(cursor=cursor))

    def open_orders(self) -> _Pages:
        return self._paged(lambda cursor: self._client.linear_open_orders_page(cursor=cursor))

    def transaction_log(self, *, start_ms: int, end_ms: int) -> _Pages:
        return self._paged(
            lambda cursor: self._client.transaction_log_page(start_ms=start_ms, end_ms=end_ms, cursor=cursor)
        )

    def usdt_wallet(self) -> BybitResponse:
        return self._client.usdt_wallet_balance()

    def order_realtime(self, physical_symbol: str, order_link_id: str) -> BybitResponse:
        return self._client.linear_order_realtime(physical_symbol, order_link_id)

    def order_history(self, physical_symbol: str, order_link_id: str) -> BybitResponse:
        return self._client.linear_order_history(physical_symbol, order_link_id)

    def executions(self, physical_symbol: str, order_link_id: str) -> _Pages:
        return self._paged(
            lambda cursor: self._client.linear_executions(physical_symbol, order_link_id=order_link_id, cursor=cursor)
        )

    def _paged(self, fetch: Callable[[str | None], BybitResponse]) -> _Pages:
        items: list[Mapping[str, Any]] = []
        times: list[int | None] = []
        cursor: str | None = None
        seen: set[str] = set()
        for _ in range(self._max_pages):
            response = fetch(cursor)
            items.extend(item for item in response.result.get("list") or [] if isinstance(item, Mapping))
            times.append(venue_time_ms(response))
            cursor = str(response.result.get("nextPageCursor") or "") or None
            if cursor is None:
                return _Pages(tuple(items), tuple(times), True)
            if cursor in seen:
                break
            seen.add(cursor)
        return _Pages(tuple(items), tuple(times), False)


# Helpers for the launcher ---------------------------------------------------------------------

KEY_ACCESS = {1: "READ_ONLY", 0: "READ_WRITE"}


def read_key_access(reader: ReadOnlyBybitReader) -> str | None:
    """`READ_ONLY` or `READ_WRITE` as `/v5/user/query-api` states it (exact int 1 or 0), else None.

    Nothing of the response (key, uid, IPs, permissions, note) is kept or logged.
    """

    try:
        response = reader.api_key_info()
        if response.ret_code != 0:
            return None
        value = response.result.get("readOnly") if isinstance(response.result, Mapping) else None
        return KEY_ACCESS.get(value) if type(value) is int else None
    except Exception as exc:  # noqa: BLE001 - a failed check refuses.
        _LOGGER.warning("key check failed: %s", describe_failure(exc))
        return None


@dataclass(frozen=True)
class ClockSkewCheck:
    ok: bool
    skew_ms: int | None
    round_trip_ms: int | None
    reason_code: str | None = None


def measure_clock_skew(
    reader: ReadOnlyBybitReader,
    *,
    local_ms: Callable[[], int] = lambda: time.time_ns() // 1_000_000,
    max_skew_ms: int = 1000,
    max_round_trip_ms: int = 1000,
) -> ClockSkewCheck:
    """Venue time in ms against the local midpoint of send and receive; a slow round trip fails."""

    try:
        sent = local_ms()
        response = reader.server_time()
        received = local_ms()
    except Exception as exc:  # noqa: BLE001 - a failed read is a failed check.
        _LOGGER.warning("clock skew check failed: %s", describe_failure(exc))
        return ClockSkewCheck(False, None, None, "SERVER_TIME_UNAVAILABLE")
    round_trip = received - sent
    if round_trip < 0 or round_trip > max_round_trip_ms:
        return ClockSkewCheck(False, None, round_trip, "ROUND_TRIP_TOO_LONG")
    venue = venue_time_ms(response)
    if venue is None:
        return ClockSkewCheck(False, None, round_trip, "VENUE_TIME_MISSING")
    skew = int(round(venue - (sent + received) / 2))
    if abs(skew) > max_skew_ms:
        return ClockSkewCheck(False, skew, round_trip, "CLOCK_SKEW_TOO_LARGE")
    return ClockSkewCheck(True, skew, round_trip)


def venue_time_ms(response: BybitResponse) -> int | None:
    """Top-level `time` of a v5 response in ms, or None."""

    try:
        value = int(str(response.time))
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


# Venue facts cache ----------------------------------------------------------------------------


@dataclass(frozen=True)
class _VenueEntry:
    instrument: FuturesInstrument | None
    position_mode: str
    fetched_at: datetime


_KNOWN_MARGIN_MODES = ("ISOLATED_MARGIN", "REGULAR_MARGIN", "PORTFOLIO_MARGIN")


class BybitVenueFactsCache:
    """In-memory instrument and account-mode facts, refreshed outside units of work.

    `hard_facts` and `venue_facts` are pure reads of this cache: no network, never raise.
    An entry older than `max_age` counts as missing. `venue_facts` is None unless
    `account/info` proved an accepted margin mode and `position/list` of the symbol an accepted
    position mode. Isolated margin and hedge mode are always accepted; cross margin and one-way mode
    only with `observe_only` (the grant facts still describe the isolated hedge profile, so no order
    may be created from them).
    """

    def __init__(
        self,
        reader: ReadOnlyBybitReader,
        *,
        symbols: Iterable[str],
        venue_facts_builder: Callable[[FuturesInstrument], dict[str, Any] | None] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        refresh_every: timedelta = timedelta(minutes=10),
        max_age: timedelta = timedelta(hours=1),
        observe_only: bool = False,
    ) -> None:
        self._reader = reader
        self._symbols = tuple(dict.fromkeys(item.strip().upper() for item in symbols))
        self._builder = venue_facts_builder
        self._clock = clock
        self._refresh_every = refresh_every
        self._max_age = max_age
        self._entries: dict[str, _VenueEntry] = {}
        self._margin_modes = {"ISOLATED_MARGIN"} | ({"REGULAR_MARGIN"} if observe_only else set())
        self._position_modes = {"HEDGE"} | ({"ONE_WAY"} if observe_only else set())
        self._margin_accepted = False
        self._margin_at: datetime | None = None
        self.margin_mode = "UNKNOWN"
        self._last_attempt: datetime | None = None
        self.refresh_failures = 0

    @property
    def symbols(self) -> tuple[str, ...]:
        return self._symbols

    def refresh(self, *, force: bool = False) -> bool:
        """Read instruments and account modes when due. Returns True when a refresh ran."""

        now = self._clock()
        if not force and self._last_attempt is not None and now - self._last_attempt < self._refresh_every:
            return False
        self._last_attempt = now
        try:
            info = self._reader.account_info()
            mode = info.result.get("marginMode")
            self._margin_accepted = isinstance(mode, str) and mode in self._margin_modes
            self._margin_at = now
            self.margin_mode = mode if mode in _KNOWN_MARGIN_MODES else "UNKNOWN"
            if self._margin_accepted and mode != "ISOLATED_MARGIN":
                _LOGGER.warning("the account uses cross margin; accepted while only observing")
        except Exception as exc:  # noqa: BLE001 - unproven mode leaves venue facts missing.
            self.refresh_failures += 1
            self._margin_accepted = False
            self.margin_mode = "UNKNOWN"
            _LOGGER.warning("account mode read failed: %s", describe_failure(exc))
        for symbol in self._symbols:
            self._refresh_symbol(symbol, now)
        return True

    def _refresh_symbol(self, symbol: str, now: datetime) -> None:
        physical = instrument_symbol_for_logical_symbol(symbol)
        try:
            raw, _ = self._reader.instrument(physical)
            instrument = None
            if raw is not None:
                parsed = instrument_from_bybit(
                    dict(raw), updated_at=_text_time(now), source=INSTRUMENT_SOURCE
                )
                instrument = with_catalog_hash(parsed, catalog_hash((parsed,)))
            positions = self._reader.symbol_positions(physical)
            indexes = {_int(item.get("positionIdx")) for item in positions.result.get("list") or []}
            mode = "UNKNOWN"
            if {1, 2} <= indexes and 0 not in indexes:
                mode = "HEDGE"
            elif indexes == {0}:
                mode = "ONE_WAY"
            self._entries[symbol] = _VenueEntry(instrument=instrument, position_mode=mode, fetched_at=now)
        except Exception as exc:  # noqa: BLE001 - one coin's failure leaves only its facts missing.
            self.refresh_failures += 1
            _LOGGER.warning("venue facts read failed for %s: %s", symbol, describe_failure(exc))

    def instrument(self, symbol: str) -> FuturesInstrument | None:
        entry = self._fresh(symbol)
        return None if entry is None else entry.instrument

    def hard_facts(self, symbol: str) -> HardExecutionFacts | None:
        try:
            instrument = self.instrument(symbol)
            if instrument is None or instrument.min_notional_value is None:
                return None
            return HardExecutionFacts(
                tick_size=instrument.tick_size,
                qty_step=instrument.qty_step,
                min_order_qty=instrument.min_order_qty,
                min_notional=instrument.min_notional_value,
                max_order_qty=instrument.max_order_qty,
                max_leverage=instrument.max_leverage,
                tradeable=instrument.is_tradeable,
            )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("hard facts unavailable for %s: %s", symbol, describe_failure(exc))
            return None

    def venue_facts(self, symbol: str) -> dict[str, Any] | None:
        try:
            entry = self._fresh(symbol)
            if entry is None or entry.instrument is None or not self.mode_proven(symbol):
                return None
            if self._builder is None:
                return None
            return self._builder(entry.instrument)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("venue facts unavailable for %s: %s", symbol, describe_failure(exc))
            return None

    def mode_proven(self, symbol: str) -> bool:
        entry = self._fresh(symbol)
        return entry is not None and entry.position_mode in self._position_modes and self._margin_proven()

    def position_modes(self) -> dict[str, int]:
        """How many symbols are known to be in each position mode."""

        entries = (self._fresh(symbol) for symbol in self._symbols)
        return dict(Counter("UNKNOWN" if entry is None else entry.position_mode for entry in entries))

    def _margin_proven(self) -> bool:
        return (
            self._margin_accepted
            and self._margin_at is not None
            and self._clock() - self._margin_at <= self._max_age
        )

    def _fresh(self, symbol: str) -> _VenueEntry | None:
        entry = self._entries.get(symbol.strip().upper())
        if entry is None or self._clock() - entry.fetched_at > self._max_age:
            return None
        return entry


def research_v1_venue_facts_builder(rules: Any) -> Callable[[FuturesInstrument], dict[str, Any] | None]:
    """Venue facts in the grant's form, built the same way as the replay and research runs."""

    def build(instrument: FuturesInstrument) -> dict[str, Any] | None:
        from triggertrade.services.research_backtest_execution import _research_v1_venue_facts

        return _research_v1_venue_facts(rules=rules, instrument=instrument)

    return build


# Port -----------------------------------------------------------------------------------------


class BybitCanonicalPort:
    """Execution and account-facts port of Stage A over the demo account (observe-only)."""

    receive_window = timedelta(milliseconds=5000)
    # Not yet measured on demo (Stage B0). Irrelevant in Stage A: observe never answers ABSENT.
    visibility_margin = timedelta(seconds=60)

    def __init__(
        self,
        *,
        reader: ReadOnlyBybitReader,
        facts: BybitVenueFactsCache,
        symbols: Iterable[str],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._reader = reader
        self._facts = facts
        self._clock = clock
        logical = tuple(dict.fromkeys(item.strip().upper() for item in symbols))
        self._physical = {symbol: instrument_symbol_for_logical_symbol(symbol) for symbol in logical}
        self._logical = {physical: symbol for symbol, physical in self._physical.items()}
        self.submit_refusals = 0
        self.cancel_noops = 0

    # CanonicalExecutionPort -------------------------------------------------------------------

    def hard_facts(self, *, symbol: str) -> HardExecutionFacts | None:
        return self._facts.hard_facts(symbol)

    def venue_facts(self, symbol: str) -> dict[str, Any] | None:
        """`ChainConfiguration.venue_facts`: a pure read of the cache."""

        return self._facts.venue_facts(symbol)

    def submit_entry(self, order: EntryOrder) -> SubmitResult:
        self.submit_refusals += 1
        _LOGGER.warning("entry create refused in Stage A for %s: %s", order.symbol, CREATES_NOT_ENABLED)
        return SubmitResult(SubmitOutcome.REJECTED, reason_code=CREATES_NOT_ENABLED)

    def cancel_entry(self, *, symbol: str, client_order_id: str) -> None:
        self.cancel_noops += 1
        _LOGGER.warning("entry cancel is not enabled in Stage A for %s %s", symbol, client_order_id)

    def observe(self, *, symbol: str, client_order_id: str) -> OrderObservation:
        try:
            return self._observe(symbol=symbol, client_order_id=client_order_id)
        except Exception as exc:  # noqa: BLE001 - a failed lookup proves nothing.
            _LOGGER.warning("order lookup failed for %s: %s", symbol, describe_failure(exc))
            return OrderObservation(OrderPresence.UNKNOWN, self._clock(), reason_code="OBSERVE_FAILED")

    def _observe(self, *, symbol: str, client_order_id: str) -> OrderObservation:
        physical = self._physical_symbol(symbol)
        realtime = self._reader.order_realtime(physical, client_order_id)
        observed_at = _from_ms(venue_time_ms(realtime)) or self._clock()
        order = _order_with_link_id(realtime, client_order_id)
        if order is None:
            history = self._reader.order_history(physical, client_order_id)
            observed_at = _from_ms(venue_time_ms(history)) or observed_at
            order = _order_with_link_id(history, client_order_id)
        if order is None:
            # Stage A never proves absence: a late create could still appear.
            return OrderObservation(OrderPresence.UNKNOWN, observed_at, reason_code="ORDER_NOT_VISIBLE")
        status = _STATUS.get(str(order.get("orderStatus", "")))
        exchange_order_id = str(order.get("orderId") or "") or None
        if status is None or exchange_order_id is None:
            return OrderObservation(OrderPresence.UNKNOWN, observed_at, reason_code="ORDER_STATUS_UNMAPPED")
        executions = self._reader.executions(physical, client_order_id)
        return OrderObservation(
            presence=OrderPresence.FOUND,
            observed_at=observed_at,
            exchange_order_id=exchange_order_id,
            entry_status=status,
            acceptance=None,
            executions=tuple(
                item
                for item in (_execution(row, exchange_order_id) for row in executions.items)
                if item is not None
            ),
            funding=(),
            protected_quantity=_ZERO,
            protection_terminal=False,
            # TP/SL executions and funding are not linked to the entry in Stage A.
            financial_facts_complete=False,
            reason_code="STAGE_A_OBSERVE_ONLY",
        )

    # AccountFactsPort -------------------------------------------------------------------------

    def snapshot(self) -> AccountSnapshot | None:
        try:
            return self._snapshot()
        except Exception as exc:  # noqa: BLE001 - a failed read is a missing snapshot.
            _LOGGER.warning("account snapshot failed: %s", describe_failure(exc))
            return None

    def _snapshot(self) -> AccountSnapshot | None:
        before = self._reader.all_positions()
        orders = self._reader.open_orders()
        after = self._reader.all_positions()
        complete = before.finished and orders.finished and after.finished
        times = (*before.venue_times_ms, *orders.venue_times_ms, *after.venue_times_ms)
        known = [value for value in times if value is not None]
        if not known:
            return None
        if len(known) != len(times):
            complete = False
        positions_before, ok_before = _positions(before.items)
        positions_after, ok_after = _positions(after.items)
        if not (ok_before and ok_after) or positions_before != positions_after:
            complete = False
        totals: dict[tuple[str, str], list[Decimal]] = {}
        for physical, direction, size in positions_after:
            key = (self._logical.get(physical, physical), direction)
            totals.setdefault(key, [_ZERO, _ZERO])[0] += size
        for row in orders.items:
            parsed = _open_entry(row)
            if parsed is False:
                complete = False
                continue
            if parsed is None:
                continue
            physical, direction, quantity = parsed
            key = (self._logical.get(physical, physical), direction)
            totals.setdefault(key, [_ZERO, _ZERO])[1] += quantity
        earliest, latest = min(known), max(known)
        exposures = tuple(
            AccountExposure(symbol=symbol, direction=direction, position_quantity=values[0], open_entry_quantity=values[1])
            for (symbol, direction), values in sorted(totals.items())
        )
        evidence = (
            f"bybit-demo-account:{earliest}:spread_ms={latest - earliest}:"
            f"positions={len(positions_after)}:orders={len(orders.items)}"
        )
        return AccountSnapshot(
            observed_at=_from_ms(earliest) or self._clock(),
            evidence_id=evidence,
            exposures=exposures,
            complete=complete,
        )

    def wallet_capital_at(self, instant: datetime) -> Decimal | None:
        """USDT wallet balance (no unrealized PnL) at exactly `instant`, or None without proof.

        Current balance minus every logged change at or after the instant. The log must agree
        with itself: its newest entry's cash balance equals the current balance, and its oldest
        entry's balance before the change equals the computed value. Any gap, unfinished paging
        or unparsable field gives None.
        """

        try:
            return self._wallet_capital_at(instant)
        except Exception as exc:  # noqa: BLE001 - no proof without a complete read.
            _LOGGER.warning("wallet history read failed: %s", describe_failure(exc))
            return None

    def _wallet_capital_at(self, instant: datetime) -> Decimal | None:
        if instant.tzinfo is None:
            return None
        wallet = self._reader.usdt_wallet()
        now_ms = venue_time_ms(wallet)
        balance = _usdt_wallet_balance(wallet.result)
        if now_ms is None or balance is None:
            return None
        start_ms = math.ceil(instant.astimezone(UTC).timestamp() * 1000)
        if start_ms > now_ms or now_ms - start_ms > _MAX_WALLET_HISTORY / timedelta(milliseconds=1):
            return None
        entries: dict[str, tuple[int, Decimal, Decimal]] = {}
        window = int(_LOG_WINDOW / timedelta(milliseconds=1))
        cursor_start = start_ms
        while True:
            # Windows overlap by one millisecond, so either reading of endTime loses nothing.
            cursor_end = min(cursor_start + window, now_ms)
            page = self._reader.transaction_log(start_ms=cursor_start, end_ms=cursor_end)
            if not page.finished:
                return None
            for row in page.items:
                parsed = _log_entry(row)
                if parsed is None:
                    return None
                identity, at, change, cash = parsed
                if at < start_ms or at > now_ms:
                    continue
                entries[identity] = (at, change, cash)
            if cursor_end >= now_ms:
                break
            cursor_start = cursor_end
        capital = balance - sum((change for _, change, _ in entries.values()), _ZERO)
        if entries:
            newest = max(at for at, _, _ in entries.values())
            oldest = min(at for at, _, _ in entries.values())
            if not any(cash == balance for at, _, cash in entries.values() if at == newest):
                return None
            if not any(cash - change == capital for at, change, cash in entries.values() if at == oldest):
                return None
        return capital

    # Internals --------------------------------------------------------------------------------

    def _physical_symbol(self, symbol: str) -> str:
        logical = symbol.strip().upper()
        return self._physical.get(logical) or instrument_symbol_for_logical_symbol(logical)


def _order_with_link_id(response: BybitResponse, client_order_id: str) -> Mapping[str, Any] | None:
    for item in response.result.get("list") or []:
        if isinstance(item, Mapping) and item.get("orderLinkId") == client_order_id:
            return item
    return None


def _execution(row: Mapping[str, Any], exchange_order_id: str) -> OrderExecution | None:
    if str(row.get("execType", "")) != "Trade" or str(row.get("orderId", "")) != exchange_order_id:
        return None
    executed_at = _from_ms(_int(row.get("execTime")))
    quantity, price, fee = _decimal(row.get("execQty")), _decimal(row.get("execPrice")), _decimal(row.get("execFee"))
    if executed_at is None or quantity is None or price is None or fee is None or not row.get("execId"):
        return None
    return OrderExecution(
        execution_id=str(row["execId"]),
        role=ExecutionRole.ENTRY,
        quantity=quantity,
        price=price,
        fee=fee,
        executed_at=executed_at,
    )


def _positions(rows: Iterable[Mapping[str, Any]]) -> tuple[frozenset[tuple[str, str, Decimal]], bool]:
    """Non-zero positions as (physical symbol, direction, size); False when a row cannot be read."""

    found: set[tuple[str, str, Decimal]] = set()
    ok = True
    for row in rows:
        size = _decimal(row.get("size"))
        symbol = str(row.get("symbol") or "").upper()
        if size is None or not symbol:
            ok = False
            continue
        if size == 0:
            continue
        direction = _direction(row)
        if direction is None:
            ok = False
            continue
        found.add((symbol, direction, abs(size)))
    return frozenset(found), ok


def _open_entry(row: Mapping[str, Any]) -> tuple[str, str, Decimal] | None | bool:
    """An open order that adds exposure; None for closing orders; False when unreadable."""

    symbol = str(row.get("symbol") or "").upper()
    if not symbol:
        return False
    if str(row.get("orderStatus", "")) not in _OPEN_STATUSES:
        return None
    if _flag(row.get("reduceOnly")) or _flag(row.get("closeOnTrigger")):
        return None
    direction = _direction(row)
    quantity = _decimal(row.get("leavesQty"))
    if quantity is None:
        qty, executed = _decimal(row.get("qty")), _decimal(row.get("cumExecQty"))
        quantity = None if qty is None or executed is None else qty - executed
    if direction is None or quantity is None:
        return False
    return symbol, direction, quantity


def _direction(row: Mapping[str, Any]) -> str | None:
    index = _int(row.get("positionIdx"))
    if index == 1:
        return "LONG"
    if index == 2:
        return "SHORT"
    side = str(row.get("side") or "")
    if index == 0 and side == "Buy":
        return "LONG"
    if index == 0 and side == "Sell":
        return "SHORT"
    return None


def _usdt_wallet_balance(result: Mapping[str, Any]) -> Decimal | None:
    found: Decimal | None = None
    for account in result.get("list") or []:
        if account.get("accountType") not in {None, "UNIFIED"}:
            continue
        for coin in account.get("coin") or []:
            if coin.get("coin") == "USDT":
                if found is not None:
                    return None
                found = _decimal(coin.get("walletBalance"))
                if found is None:
                    return None
    return found


def _log_entry(row: Mapping[str, Any]) -> tuple[str, int, Decimal, Decimal] | None:
    if row.get("currency") not in {None, "USDT"}:
        return None
    identity = str(row.get("id") or "")
    at = _int(row.get("transactionTime"))
    change, cash = _decimal(row.get("change")), _decimal(row.get("cashBalance"))
    if not identity or at is None or change is None or cash is None:
        return None
    return identity, at, change, cash


def _flag(value: Any) -> bool:
    return value is True or str(value).lower() == "true"


def _decimal(value: Any) -> Decimal | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return result if result.is_finite() else None


def _int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _from_ms(value: int | None) -> datetime | None:
    if value is None:
        return None
    seconds, millis = divmod(value, 1000)
    return datetime.fromtimestamp(seconds, tz=UTC) + timedelta(milliseconds=millis)


def _text_time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


__all__ = [
    "CREATES_NOT_ENABLED",
    "STAGE_A_PROFILE_VERSION",
    "BybitCanonicalPort",
    "BybitVenueFactsCache",
    "ClockSkewCheck",
    "ReadOnlyBybitReader",
    "measure_clock_skew",
    "read_key_access",
    "research_v1_venue_facts_builder",
    "venue_time_ms",
]
