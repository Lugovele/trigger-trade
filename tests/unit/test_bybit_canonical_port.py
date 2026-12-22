"""Stage A Bybit canonical port over a scripted fake transport (no network)."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
import logging
from urllib.parse import parse_qs, urlsplit

import pytest

from triggertrade.config import ApiCredentials
from triggertrade.exchanges.bybit import BybitDemoReadClient, DemoRateLimiter, demo_only_transport
from triggertrade.execution.bybit_canonical import (
    CREATES_NOT_ENABLED,
    BybitCanonicalPort,
    BybitVenueFactsCache,
    ReadOnlyBybitReader,
)
from triggertrade.execution.canonical_port import (
    EntryOrder,
    EntryStatus,
    OrderPresence,
    SubmitOutcome,
)


FAKE_KEY = "fake-port-key-a81c"
FAKE_SECRET = "fake-port-secret-77d0"
T0 = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
T0_MS = int(T0.timestamp() * 1000)
SYMBOLS = ("BTCUSDT", "PEPEUSDT")


class FakeVenue:
    """Answers by path; a handler returns (result, venue time ms) or raises."""

    def __init__(self) -> None:
        self.handlers: dict[str, object] = {}
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.count = defaultdict(int)

    def __call__(self, request, timeout):
        parts = urlsplit(request.full_url)
        query = {key: values[0] for key, values in parse_qs(parts.query).items()}
        self.calls.append((parts.path, query))
        self.count[parts.path] += 1
        handler = self.handlers.get(parts.path)
        if handler is None:
            raise OSError(f"no handler; key {FAKE_KEY}")
        answer = handler(query)
        if isinstance(answer, bytes):
            return answer
        result, time_ms = answer
        return json.dumps({"retCode": 0, "retMsg": "OK", "result": result, "time": time_ms}).encode()


def _port(venue: FakeVenue, *, now=T0, builder=None, max_pages=20):
    clock = {"now": now}
    limiter = DemoRateLimiter(sleep=lambda seconds: None)
    client = BybitDemoReadClient(
        credentials=ApiCredentials(api_key=FAKE_KEY, api_secret=FAKE_SECRET),
        linear_symbols={"BTCUSDT", "1000PEPEUSDT"},
        transport=demo_only_transport(venue, limiter=limiter),
    )
    reader = ReadOnlyBybitReader(client, max_pages=max_pages)
    facts = BybitVenueFactsCache(
        reader, symbols=SYMBOLS, venue_facts_builder=builder, clock=lambda: clock["now"]
    )
    port = BybitCanonicalPort(reader=reader, facts=facts, symbols=SYMBOLS, clock=lambda: clock["now"])
    return port, facts, clock


def _instrument_payload(symbol: str) -> dict:
    return {
        "symbol": symbol,
        "contractType": "LinearPerpetual",
        "status": "Trading",
        "baseCoin": symbol.removesuffix("USDT"),
        "quoteCoin": "USDT",
        "settleCoin": "USDT",
        "priceScale": "2",
        "priceFilter": {"tickSize": "0.10"},
        "lotSizeFilter": {
            "qtyStep": "0.001",
            "minOrderQty": "0.001",
            "maxOrderQty": "100",
            "minNotionalValue": "5",
            "maxMktOrderQty": "50",
        },
        "leverageFilter": {"minLeverage": "1", "maxLeverage": "100", "leverageStep": "0.01"},
    }


def _venue_with_facts(*, margin="ISOLATED_MARGIN", indexes=(1, 2)) -> FakeVenue:
    venue = FakeVenue()
    venue.handlers["/v5/account/info"] = lambda q: ({"marginMode": margin, "unifiedMarginStatus": 5}, T0_MS)
    venue.handlers["/v5/market/instruments-info"] = lambda q: ({"list": [_instrument_payload(q["symbol"])]}, T0_MS)
    venue.handlers["/v5/position/list"] = lambda q: (
        {"list": [{"symbol": q.get("symbol"), "positionIdx": index, "size": "0", "side": ""} for index in indexes]},
        T0_MS,
    )
    return venue


def _order(**overrides) -> EntryOrder:
    values = dict(
        client_order_id="tt-entry-1",
        symbol="BTCUSDT",
        direction="LONG",
        quantity=Decimal("0.01"),
        price=Decimal("90000"),
        take_profit=Decimal("91000"),
        stop_loss=Decimal("89000"),
        leverage=Decimal("2"),
        requested_at=T0,
    )
    values.update(overrides)
    return EntryOrder(**values)


# Stage A writes -----------------------------------------------------------------------------------


def test_submit_is_rejected_without_any_network_call():
    venue = FakeVenue()
    port, _, _ = _port(venue)

    result = port.submit_entry(_order())

    assert result.outcome is SubmitOutcome.REJECTED
    assert result.reason_code == CREATES_NOT_ENABLED
    assert result.exchange_order_id is None
    assert venue.calls == []


def test_cancel_is_a_logged_no_op_without_any_network_call(caplog):
    venue = FakeVenue()
    port, _, _ = _port(venue)
    caplog.set_level(logging.WARNING)

    assert port.cancel_entry(symbol="BTCUSDT", client_order_id="tt-entry-1") is None

    assert venue.calls == []
    assert port.cancel_noops == 1
    assert "not enabled" in caplog.text


def test_reader_exposes_no_create_or_cancel():
    names = {name for name in dir(ReadOnlyBybitReader) if not name.startswith("__")}

    assert not any(word in name for name in names for word in ("create", "cancel", "submit", "amend", "post"))


# Hard and venue facts -----------------------------------------------------------------------------


def test_hard_facts_come_from_the_cache_without_network():
    venue = _venue_with_facts()
    port, facts, _ = _port(venue)
    assert port.hard_facts(symbol="BTCUSDT") is None

    assert facts.refresh() is True
    calls = len(venue.calls)
    hard = port.hard_facts(symbol="PEPEUSDT")

    assert len(venue.calls) == calls
    assert hard is not None and hard.tradeable
    assert hard.tick_size == Decimal("0.10") and hard.min_notional == Decimal("5")
    queried = {query.get("symbol") for path, query in venue.calls if path == "/v5/market/instruments-info"}
    assert queried == {"BTCUSDT", "1000PEPEUSDT"}


def test_cache_refresh_is_throttled_and_old_facts_are_missing():
    venue = _venue_with_facts()
    port, facts, clock = _port(venue)
    facts.refresh()

    clock["now"] = T0 + timedelta(minutes=5)
    assert facts.refresh() is False
    clock["now"] = T0 + timedelta(minutes=61)
    assert port.hard_facts(symbol="BTCUSDT") is None
    venue.handlers["/v5/market/instruments-info"] = lambda q: (_ for _ in ()).throw(OSError("down"))
    assert facts.refresh() is True
    assert port.hard_facts(symbol="BTCUSDT") is None


def test_venue_facts_need_proven_hedge_mode_and_isolated_margin():
    built = []

    def builder(instrument):
        built.append(instrument.symbol)
        return {"instrument": {"symbol": instrument.symbol}}

    port, facts, _ = _port(_venue_with_facts(), builder=builder)
    facts.refresh()
    assert port.venue_facts("PEPEUSDT") == {"instrument": {"symbol": "1000PEPEUSDT"}}

    for venue in (_venue_with_facts(margin="REGULAR_MARGIN"), _venue_with_facts(indexes=(0,))):
        other, other_facts, _ = _port(venue, builder=builder)
        other_facts.refresh()
        assert other.venue_facts("BTCUSDT") is None
        assert other.hard_facts(symbol="BTCUSDT") is not None


@pytest.mark.parametrize(
    ("margin", "indexes", "proven"),
    [
        ("ISOLATED_MARGIN", (1, 2), True),
        ("REGULAR_MARGIN", (1, 2), True),
        ("REGULAR_MARGIN", (0,), True),
        ("ISOLATED_MARGIN", (0,), True),
        ("ISOLATED_MARGIN", (0, 1, 2), False),
        ("ISOLATED_MARGIN", (1,), False),
        ("ISOLATED_MARGIN", (), False),
        ("PORTFOLIO_MARGIN", (1, 2), False),
        (None, (1, 2), False),
        (["REGULAR_MARGIN"], (1, 2), False),
    ],
)
def test_cross_margin_and_one_way_mode_are_accepted_only_while_observing(margin, indexes, proven):
    venue = _venue_with_facts(margin=margin, indexes=indexes)
    port, _, _ = _port(venue)
    facts = BybitVenueFactsCache(
        port._reader,
        symbols=("BTCUSDT",),
        venue_facts_builder=lambda instrument: {},
        clock=lambda: T0,
        observe_only=True,
    )
    facts.refresh()
    assert facts.mode_proven("BTCUSDT") is proven
    assert facts.margin_mode == (margin if isinstance(margin, str) else "UNKNOWN")
    assert (facts.venue_facts("BTCUSDT") is not None) is proven


def test_venue_facts_never_raise():
    def builder(instrument):
        raise ValueError(f"bad {FAKE_KEY}")

    venue = _venue_with_facts()
    venue.handlers["/v5/account/info"] = lambda q: (_ for _ in ()).throw(OSError("down"))
    port, facts, _ = _port(venue, builder=builder)
    facts.refresh()
    assert port.venue_facts("BTCUSDT") is None

    port, facts, _ = _port(_venue_with_facts(), builder=builder)
    facts.refresh()
    assert port.venue_facts("BTCUSDT") is None


# Snapshot -----------------------------------------------------------------------------------------


def _positions(*rows):
    return list(rows)


def _account_venue(positions_sequence, orders, *, times=(T0_MS + 40, T0_MS + 10, T0_MS + 90)):
    venue = FakeVenue()
    sequence = iter(positions_sequence)
    time_iter = iter(times)
    venue.handlers["/v5/position/list"] = lambda q: ({"list": next(sequence), "nextPageCursor": ""}, next(time_iter))
    venue.handlers["/v5/order/realtime"] = lambda q: ({"list": orders, "nextPageCursor": ""}, next(time_iter))
    return venue


def test_snapshot_maps_positions_and_entry_orders_of_every_symbol():
    positions = [
        {"symbol": "BTCUSDT", "positionIdx": 1, "side": "Buy", "size": "0.010"},
        {"symbol": "BTCUSDT", "positionIdx": 2, "side": "", "size": "0"},
        {"symbol": "1000PEPEUSDT", "positionIdx": 2, "side": "Sell", "size": "300"},
        {"symbol": "XRPUSDT", "positionIdx": 1, "side": "Buy", "size": "5"},
    ]
    orders = [
        {"symbol": "BTCUSDT", "positionIdx": 2, "side": "Sell", "orderStatus": "New", "leavesQty": "0.02",
         "reduceOnly": False, "closeOnTrigger": False},
        {"symbol": "BTCUSDT", "positionIdx": 1, "side": "Sell", "orderStatus": "Untriggered", "leavesQty": "0.01",
         "reduceOnly": True, "closeOnTrigger": True, "stopOrderType": "StopLoss"},
        {"symbol": "SOLUSDT", "positionIdx": 1, "side": "Buy", "orderStatus": "PartiallyFilled", "leavesQty": "1",
         "reduceOnly": False},
    ]
    port, _, _ = _port(_account_venue([positions, positions], orders))

    snapshot = port.snapshot()

    assert snapshot is not None and snapshot.complete
    exposures = {(item.symbol, item.direction): (item.position_quantity, item.open_entry_quantity)
                 for item in snapshot.exposures}
    assert exposures == {
        ("BTCUSDT", "LONG"): (Decimal("0.010"), Decimal("0")),
        ("BTCUSDT", "SHORT"): (Decimal("0"), Decimal("0.02")),
        ("PEPEUSDT", "SHORT"): (Decimal("300"), Decimal("0")),
        ("SOLUSDT", "LONG"): (Decimal("0"), Decimal("1")),
        ("XRPUSDT", "LONG"): (Decimal("5"), Decimal("0")),
    }
    assert snapshot.observed_at == datetime.fromtimestamp((T0_MS + 10) / 1000, tz=UTC)
    assert "spread_ms=80" in snapshot.evidence_id


def test_positions_read_before_and_after_orders_must_agree():
    before = [{"symbol": "BTCUSDT", "positionIdx": 1, "side": "Buy", "size": "0.01"}]
    after = [{"symbol": "BTCUSDT", "positionIdx": 1, "side": "Buy", "size": "0.02"}]
    venue = _account_venue([before, after], [])
    port, _, _ = _port(venue)

    snapshot = port.snapshot()

    assert snapshot is not None and not snapshot.complete
    order = [path for path, _ in venue.calls]
    assert order == ["/v5/position/list", "/v5/order/realtime", "/v5/position/list"]


def test_unfinished_paging_gives_an_incomplete_snapshot():
    venue = FakeVenue()
    venue.handlers["/v5/position/list"] = lambda q: ({"list": [], "nextPageCursor": "same"}, T0_MS)
    venue.handlers["/v5/order/realtime"] = lambda q: ({"list": [], "nextPageCursor": ""}, T0_MS)
    port, _, _ = _port(venue, max_pages=3)

    snapshot = port.snapshot()

    assert snapshot is not None and not snapshot.complete


def test_paging_follows_cursors():
    pages = {
        None: ([{"symbol": "BTCUSDT", "positionIdx": 1, "side": "Buy", "size": "1"}], "c2"),
        "c2": ([{"symbol": "1000PEPEUSDT", "positionIdx": 2, "side": "Sell", "size": "2"}], ""),
    }
    venue = FakeVenue()
    venue.handlers["/v5/position/list"] = lambda q: (
        {"list": pages[q.get("cursor")][0], "nextPageCursor": pages[q.get("cursor")][1]}, T0_MS
    )
    venue.handlers["/v5/order/realtime"] = lambda q: ({"list": [], "nextPageCursor": ""}, T0_MS)
    port, _, _ = _port(venue)

    snapshot = port.snapshot()

    assert snapshot.complete
    assert {item.symbol for item in snapshot.exposures} == {"BTCUSDT", "PEPEUSDT"}
    position_queries = [query for path, query in venue.calls if path == "/v5/position/list"]
    assert all(query["settleCoin"] == "USDT" and query["category"] == "linear" for query in position_queries)


def test_unreadable_rows_make_the_snapshot_incomplete():
    positions = [{"symbol": "BTCUSDT", "positionIdx": 1, "side": "Buy", "size": "abc"}]
    port, _, _ = _port(_account_venue([positions, positions], []))

    assert port.snapshot().complete is False


@pytest.mark.parametrize("failure", ["exception", "venue_error", "bad_json"])
def test_snapshot_failures_give_none_and_never_leak(failure, caplog):
    venue = FakeVenue()
    if failure == "exception":
        venue.handlers["/v5/position/list"] = lambda q: (_ for _ in ()).throw(OSError(f"down {FAKE_SECRET}"))
    elif failure == "venue_error":
        venue.handlers["/v5/position/list"] = lambda q: json.dumps(
            {"retCode": 10002, "retMsg": f"bad key {FAKE_KEY}", "result": {}}
        ).encode()
    else:
        venue.handlers["/v5/position/list"] = lambda q: b"<html>" + FAKE_KEY.encode()
    port, _, _ = _port(venue)

    assert port.snapshot() is None
    assert FAKE_KEY not in caplog.text and FAKE_SECRET not in caplog.text


# Wallet history -----------------------------------------------------------------------------------


def _wallet_venue(balance: str, entries, *, now_ms=T0_MS, next_cursor=""):
    venue = FakeVenue()
    venue.handlers["/v5/account/wallet-balance"] = lambda q: (
        {"list": [{"accountType": "UNIFIED", "coin": [{"coin": "USDT", "walletBalance": balance}]}]}, now_ms
    )

    def log(query):
        start, end = int(query["startTime"]), int(query["endTime"])
        rows = [item for item in entries if start <= int(item["transactionTime"]) <= end]
        return {"list": rows, "nextPageCursor": next_cursor}, now_ms

    venue.handlers["/v5/account/transaction-log"] = log
    return venue


def _entry(identity, at_ms, change, cash):
    return {"id": identity, "currency": "USDT", "transactionTime": str(at_ms), "change": change,
            "cashBalance": cash, "type": "TRADE"}


def test_wallet_capital_without_later_changes_is_the_current_balance():
    port, _, _ = _port(_wallet_venue("1000.5", []))

    assert port.wallet_capital_at(T0 - timedelta(hours=2)) == Decimal("1000.5")


def test_wallet_capital_subtracts_every_change_at_or_after_the_instant():
    instant = T0 - timedelta(hours=1)
    at = int(instant.timestamp() * 1000)
    entries = [
        _entry("e0", at - 1, "-5", "1005"),
        _entry("e1", at, "-1.5", "1003.5"),
        _entry("e2", at + 60_000, "2", "1005.5"),
        _entry("e3", at + 120_000, "-0.5", "1005"),
    ]
    port, _, _ = _port(_wallet_venue("1005", entries))

    assert port.wallet_capital_at(instant) == Decimal("1005")
    assert port.wallet_capital_at(instant + timedelta(milliseconds=1)) == Decimal("1003.5")


def test_wallet_capital_is_none_when_the_log_does_not_agree_with_itself():
    instant = T0 - timedelta(hours=1)
    at = int(instant.timestamp() * 1000)
    newest_mismatch = [_entry("e1", at + 5, "-1", "998")]
    oldest_mismatch = [_entry("e1", at + 5, "-1", "999"), _entry("e2", at + 9, "0", "999")]

    port, _, _ = _port(_wallet_venue("999", newest_mismatch))
    assert port.wallet_capital_at(instant) is None
    port, _, _ = _port(_wallet_venue("999", [_entry("e1", at + 5, "-1", "999")]))
    assert port.wallet_capital_at(instant) == Decimal("1000")
    oldest_mismatch[0]["cashBalance"] = "1001"
    port, _, _ = _port(_wallet_venue("999", oldest_mismatch))
    assert port.wallet_capital_at(instant) is None


def test_wallet_history_longer_than_seven_days_is_read_in_windows():
    instant = T0 - timedelta(days=10)
    at = int(instant.timestamp() * 1000)
    entries = [_entry("e1", at + 1000, "-2", "998"), _entry("e2", T0_MS - 1000, "3", "1001")]
    venue = _wallet_venue("1001", entries)
    port, _, _ = _port(venue)

    assert port.wallet_capital_at(instant) == Decimal("1000")
    windows = [(int(q["startTime"]), int(q["endTime"])) for path, q in venue.calls
               if path == "/v5/account/transaction-log"]
    assert len(windows) == 2
    assert all(end - start <= 7 * 86_400_000 for start, end in windows)
    assert windows[0][0] == at and windows[-1][1] == T0_MS


@pytest.mark.parametrize(
    "case", ["future", "naive", "too_old", "unfinished_paging", "bad_field", "wallet_missing", "failure"]
)
def test_wallet_capital_is_none_without_proof(case):
    instant = T0 - timedelta(hours=1)
    venue = _wallet_venue("1000", [])
    if case == "future":
        instant = T0 + timedelta(seconds=1)
    elif case == "naive":
        instant = instant.replace(tzinfo=None)
    elif case == "too_old":
        instant = T0 - timedelta(days=31)
    elif case == "unfinished_paging":
        venue = _wallet_venue("1000", [], next_cursor="again")
    elif case == "bad_field":
        venue = _wallet_venue("1000", [_entry("e1", T0_MS - 10, "x", "1000")])
    elif case == "wallet_missing":
        venue.handlers["/v5/account/wallet-balance"] = lambda q: ({"list": []}, T0_MS)
    else:
        venue.handlers["/v5/account/transaction-log"] = lambda q: (_ for _ in ()).throw(OSError("down"))
    port, _, _ = _port(venue)

    assert port.wallet_capital_at(instant) is None


# Observe ------------------------------------------------------------------------------------------


def _observe_venue(realtime, history, executions):
    venue = FakeVenue()
    venue.handlers["/v5/order/realtime"] = lambda q: ({"list": realtime}, T0_MS + 5)
    venue.handlers["/v5/order/history"] = lambda q: ({"list": history}, T0_MS + 7)
    venue.handlers["/v5/execution/list"] = lambda q: ({"list": executions, "nextPageCursor": ""}, T0_MS + 9)
    return venue


def test_observe_maps_a_found_order_without_acceptance_proof():
    order = {"orderId": "ex-1", "orderLinkId": "tt-entry-1", "orderStatus": "PartiallyFilled", "symbol": "BTCUSDT"}
    executions = [
        {"execId": "x1", "orderId": "ex-1", "execType": "Trade", "execQty": "0.004", "execPrice": "90000",
         "execFee": "0.072", "execTime": str(T0_MS)},
        {"execId": "f1", "orderId": "ex-1", "execType": "Funding", "execQty": "0", "execPrice": "90000",
         "execFee": "0.01", "execTime": str(T0_MS)},
    ]
    venue = _observe_venue([order], [], executions)
    port, _, _ = _port(venue)

    observation = port.observe(symbol="BTCUSDT", client_order_id="tt-entry-1")

    assert observation.presence is OrderPresence.FOUND
    assert observation.entry_status is EntryStatus.WORKING
    assert observation.exchange_order_id == "ex-1"
    assert observation.acceptance is None
    assert [item.execution_id for item in observation.executions] == ["x1"]
    assert observation.executions[0].fee == Decimal("0.072")
    assert observation.financial_facts_complete is False
    assert observation.observed_at == datetime.fromtimestamp((T0_MS + 5) / 1000, tz=UTC)
    assert venue.count["/v5/order/history"] == 0


def test_observe_falls_back_to_history_and_maps_terminal_states():
    order = {"orderId": "ex-2", "orderLinkId": "tt-entry-1", "orderStatus": "Cancelled", "symbol": "1000PEPEUSDT"}
    venue = _observe_venue([], [order], [])
    port, _, _ = _port(venue)

    observation = port.observe(symbol="PEPEUSDT", client_order_id="tt-entry-1")

    assert observation.presence is OrderPresence.FOUND
    assert observation.entry_status is EntryStatus.CANCELLED
    symbols = {query["symbol"] for _, query in venue.calls}
    assert symbols == {"1000PEPEUSDT"}


@pytest.mark.parametrize("case", ["missing", "other_link_id", "unmapped_status", "failure"])
def test_observe_never_answers_absent(case, caplog):
    realtime, history = [], []
    if case == "other_link_id":
        realtime = [{"orderId": "ex-9", "orderLinkId": "someone-else", "orderStatus": "New"}]
    if case == "unmapped_status":
        realtime = [{"orderId": "ex-9", "orderLinkId": "tt-entry-1", "orderStatus": "Mystery"}]
    venue = _observe_venue(realtime, history, [])
    if case == "failure":
        venue.handlers["/v5/order/realtime"] = lambda q: (_ for _ in ()).throw(OSError(f"down {FAKE_KEY}"))
    port, _, _ = _port(venue)

    observation = port.observe(symbol="BTCUSDT", client_order_id="tt-entry-1")

    assert observation.presence is OrderPresence.UNKNOWN
    assert observation.acceptance is None
    assert FAKE_KEY not in caplog.text


def test_no_port_method_logs_secrets_or_raises_on_total_outage(caplog):
    def broken(request, timeout):
        raise OSError(f"key={FAKE_KEY} secret={FAKE_SECRET}")

    port, facts, _ = _port(broken)  # type: ignore[arg-type]
    caplog.set_level(logging.DEBUG)

    facts.refresh()
    assert port.hard_facts(symbol="BTCUSDT") is None
    assert port.venue_facts("BTCUSDT") is None
    assert port.snapshot() is None
    assert port.wallet_capital_at(T0 - timedelta(hours=1)) is None
    assert port.observe(symbol="BTCUSDT", client_order_id="tt-entry-1").presence is OrderPresence.UNKNOWN
    assert port.submit_entry(_order()).reason_code == CREATES_NOT_ENABLED
    port.cancel_entry(symbol="BTCUSDT", client_order_id="tt-entry-1")

    assert FAKE_KEY not in caplog.text and FAKE_SECRET not in caplog.text
    assert "Traceback" not in caplog.text
