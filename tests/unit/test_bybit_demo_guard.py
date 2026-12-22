"""Demo-only transport, demo read client, key check and clock skew (no network)."""

from __future__ import annotations

import io
import json
import logging
from email.message import Message
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import BaseHandler, Request
from urllib.response import addinfourl

import pytest

from triggertrade.config import ApiCredentials
from triggertrade.exchanges.bybit import (
    DEMO_GET_PATHS,
    DEMO_HOST,
    DEMO_MAX_RESPONSE_BYTES,
    BybitApiError,
    BybitDemoClient,
    BybitDemoReadClient,
    DemoOnlyTransport,
    DemoRateLimiter,
    DemoTransportError,
    DemoUrlopenTransport,
    build_demo_opener,
    demo_only_transport,
)
from triggertrade.execution.bybit_canonical import ReadOnlyBybitReader, measure_clock_skew, read_key_access


FAKE_KEY = "fake-demo-key-7f3a9c"
FAKE_SECRET = "fake-demo-secret-41be02"
CREDENTIALS = ApiCredentials(api_key=FAKE_KEY, api_secret=FAKE_SECRET)
ROOT = Path(__file__).resolve().parents[2]


def _body(result=None, *, ret_code=0, ret_msg="OK", time_ms=1_766_400_000_000):
    return json.dumps({"retCode": ret_code, "retMsg": ret_msg, "result": result or {}, "time": time_ms}).encode()


class _FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def _limiter(clock: _FakeClock | None = None) -> DemoRateLimiter:
    clock = clock or _FakeClock()
    return DemoRateLimiter(clock=clock, sleep=clock.sleep, jitter=lambda: 0.5)


class _Recorder:
    def __init__(self, body: bytes | None = None) -> None:
        self.requests: list[Request] = []
        self.body = body if body is not None else _body()

    def __call__(self, request: Request, timeout: int) -> bytes:
        self.requests.append(request)
        return self.body


# Guard ------------------------------------------------------------------------------------------


def test_allowlisted_get_reaches_inner_transport_and_is_counted():
    inner = _Recorder()
    guard = demo_only_transport(inner, limiter=_limiter())

    guard(Request(f"https://{DEMO_HOST}/v5/market/time", method="GET"), 10)

    assert len(inner.requests) == 1
    counters = guard.counters()
    assert counters.get_calls == 1
    assert counters.post_calls == 0
    assert counters.sent_by_path == {"/v5/market/time": 1}


@pytest.mark.parametrize(
    "url",
    [
        "https://api.bybit.com/v5/market/time",
        "https://api-testnet.bybit.com/v5/market/time",
        "http://api-demo.bybit.com/v5/market/time",
        "https://api-demo.bybit.com@evil.example/v5/market/time",
        "https://user@api-demo.bybit.com/v5/market/time",
        "https://api-demo.bybit.com.evil.example/v5/market/time",
        "https://api-demo.bybit.com:443/v5/market/time",
        "https://api-demo.bybit.com:8443/v5/market/time",
        "https://api-demo.bybit.com/v5/market/%74ime",
        "https://api-demo.bybit.com/v5/market/time/extra",
        "https://api-demo.bybit.com/v5/market",
        "https://api-demo.bybit.com/v5/market/../account/wallet-balance",
        "https://api-demo.bybit.com/v5/market/time#frag",
        "https://api-demo.bybit.com/v5/order/create",
        "https://api-demo.bybit.com/v5/order/cancel",
        "https://api-demo.bybit.com/v5/position/set-leverage",
        "https://api-demo.bybit.com/V5/market/time",
    ],
)
def test_guard_refuses_every_request_outside_the_demo_allowlist(url):
    inner = _Recorder()
    guard = demo_only_transport(inner, limiter=_limiter())

    with pytest.raises(DemoTransportError) as error:
        guard(Request(url, method="GET"), 10)

    assert inner.requests == []
    assert error.value.safe_reason == "REQUEST_NOT_ALLOWED"
    assert "evil" not in str(error.value)
    assert guard.counters().refused == 1


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS", "get"])
def test_guard_refuses_every_method_but_get(method):
    inner = _Recorder()
    guard = demo_only_transport(inner, limiter=_limiter())

    with pytest.raises(DemoTransportError):
        guard(Request(f"https://{DEMO_HOST}/v5/market/time", method=method), 10)

    assert inner.requests == []
    counters = guard.counters()
    assert counters.get_calls == 0
    if method == "POST":
        assert counters.post_calls == 1
    else:
        assert counters.other_method_calls == 1


def test_guard_refuses_a_get_with_a_body_and_a_host_header_override():
    inner = _Recorder()
    guard = demo_only_transport(inner, limiter=_limiter())
    url = f"https://{DEMO_HOST}/v5/market/time"

    with pytest.raises(DemoTransportError):
        guard(Request(url, data=b"{}", method="GET"), 10)
    with pytest.raises(DemoTransportError):
        guard(Request(url, headers={"Host": "evil.example"}, method="GET"), 10)

    assert inner.requests == []


def test_every_allowlisted_path_is_a_read_path():
    assert all(path.startswith("/v5/") for path in DEMO_GET_PATHS)
    assert not any(word in path for path in DEMO_GET_PATHS for word in ("create", "cancel", "amend", "set-", "switch"))


def test_oversized_body_is_a_failed_read():
    guard = demo_only_transport(_Recorder(b"x" * (DEMO_MAX_RESPONSE_BYTES + 1)), limiter=_limiter())

    with pytest.raises(DemoTransportError) as error:
        guard(Request(f"https://{DEMO_HOST}/v5/market/time", method="GET"), 10)

    assert error.value.safe_reason == "RESPONSE_TOO_LARGE"
    assert guard.counters().failed == 1


def test_inner_failure_text_never_leaves_the_guard():
    def inner(request, timeout):
        raise OSError(f"connection to {FAKE_KEY} failed with body {{'secret': '{FAKE_SECRET}'}}")

    guard = demo_only_transport(inner, limiter=_limiter())

    with pytest.raises(DemoTransportError) as error:
        guard(Request(f"https://{DEMO_HOST}/v5/market/time", method="GET"), 10)

    assert FAKE_KEY not in str(error.value)
    assert FAKE_SECRET not in str(error.value)
    assert error.value.__cause__ is None and error.value.__suppress_context__


# Redirects and proxies through the real opener -------------------------------------------------


class _ScriptedHttps(BaseHandler):
    handler_order = 100

    def __init__(self, code: int = 302, body: bytes = b"", location: str = "https://evil.example/steal") -> None:
        self.code = code
        self.body = body
        self.location = location
        self.requests: list[Request] = []

    def https_open(self, request):
        self.requests.append(request)
        headers = Message()
        if self.location:
            headers["Location"] = self.location
        response = addinfourl(io.BytesIO(self.body), headers, request.full_url, self.code)
        response.msg = "Found" if self.code == 302 else "OK"
        return response


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_redirect_to_another_host_makes_no_second_request_and_leaks_no_key(code, caplog):
    handler = _ScriptedHttps(code=code)
    transport = DemoOnlyTransport(DemoUrlopenTransport(build_demo_opener(handler)), limiter=_limiter())
    client = BybitDemoReadClient(credentials=CREDENTIALS, linear_symbols={"BTCUSDT"}, transport=transport)
    caplog.set_level(logging.DEBUG)

    with pytest.raises(BybitApiError) as error:
        client.usdt_wallet_balance()

    assert len(handler.requests) == 1
    assert urlsplit(handler.requests[0].full_url).hostname == DEMO_HOST
    text = str(error.value)
    assert "REDIRECT_REFUSED" in text
    for secret in (FAKE_KEY, FAKE_SECRET, "evil.example"):
        assert secret not in text
        assert secret not in caplog.text
    assert transport.counters().failed == 1


def test_redirect_without_location_is_also_a_failed_read():
    handler = _ScriptedHttps(code=302, location="")
    transport = DemoOnlyTransport(DemoUrlopenTransport(build_demo_opener(handler)), limiter=_limiter())

    with pytest.raises(DemoTransportError) as error:
        transport(Request(f"https://{DEMO_HOST}/v5/market/time", method="GET"), 10)

    assert error.value.safe_reason == "REDIRECT_REFUSED"
    assert len(handler.requests) == 1


def test_environment_proxies_are_ignored(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("https_proxy", "http://proxy.invalid:3128")
    handler = _ScriptedHttps(code=200, body=_body(), location="")
    transport = DemoUrlopenTransport(build_demo_opener(handler))

    transport(Request(f"https://{DEMO_HOST}/v5/market/time", method="GET"), 10)

    assert len(handler.requests) == 1
    assert not handler.requests[0].has_proxy()
    assert handler.requests[0].host == DEMO_HOST


def test_real_transport_reads_at_most_one_byte_over_the_cap():
    handler = _ScriptedHttps(code=200, body=b"y" * (DEMO_MAX_RESPONSE_BYTES + 10), location="")
    guard = DemoOnlyTransport(DemoUrlopenTransport(build_demo_opener(handler)), limiter=_limiter())

    with pytest.raises(DemoTransportError) as error:
        guard(Request(f"https://{DEMO_HOST}/v5/market/time", method="GET"), 10)

    assert error.value.safe_reason == "RESPONSE_TOO_LARGE"


# Rate limiter -----------------------------------------------------------------------------------


def test_limiter_spaces_requests_per_path_and_globally():
    clock = _FakeClock()
    guard = demo_only_transport(_Recorder(), limiter=_limiter(clock))
    url = f"https://{DEMO_HOST}/v5/market/time"

    guard(Request(url, method="GET"), 10)
    guard(Request(url, method="GET"), 10)
    guard(Request(f"https://{DEMO_HOST}/v5/market/kline", method="GET"), 10)

    assert clock.slept == [pytest.approx(0.1), pytest.approx(0.05)]


def test_retcode_10006_starts_a_backoff_that_refuses_without_a_socket():
    clock = _FakeClock()
    inner = _Recorder(_body(ret_code=10006, ret_msg="Too many visits!"))
    guard = demo_only_transport(inner, limiter=_limiter(clock))
    url = f"https://{DEMO_HOST}/v5/market/time"

    guard(Request(url, method="GET"), 10)
    with pytest.raises(DemoTransportError) as error:
        guard(Request(url, method="GET"), 10)

    assert error.value.safe_reason == "THROTTLED"
    assert len(inner.requests) == 1
    assert guard.counters().throttled == 2
    clock.now += 2.0 + 0.5 * 2.0 + 0.01
    inner.body = _body()
    guard(Request(url, method="GET"), 10)
    assert len(inner.requests) == 2


@pytest.mark.parametrize("status", [403, 429])
def test_http_403_and_429_back_off_with_growing_delay(status):
    clock = _FakeClock()
    calls = []

    def inner(request, timeout):
        calls.append(request)
        raise HTTPError(request.full_url, status, "slow down", Message(), io.BytesIO(b"secret body"))

    limiter = _limiter(clock)
    guard = demo_only_transport(inner, limiter=limiter)
    url = f"https://{DEMO_HOST}/v5/market/time"

    with pytest.raises(DemoTransportError) as error:
        guard(Request(url, method="GET"), 10)
    assert error.value.safe_reason == f"HTTP_{status}"
    assert "secret body" not in str(error.value)
    assert limiter.in_backoff
    clock.now += 10
    with pytest.raises(DemoTransportError):
        guard(Request(url, method="GET"), 10)
    assert limiter.penalize() == pytest.approx(2.0 * 4 + 1.0)
    assert len(calls) == 2


def test_client_turns_throttling_into_a_failed_read_without_venue_text():
    clock = _FakeClock()
    inner = _Recorder(_body(ret_code=10006, ret_msg=f"rate limit for {FAKE_KEY}"))
    client = BybitDemoReadClient(
        credentials=CREDENTIALS,
        linear_symbols={"BTCUSDT"},
        transport=demo_only_transport(inner, limiter=_limiter(clock)),
    )

    with pytest.raises(BybitApiError) as first:
        client.server_time()
    with pytest.raises(BybitApiError) as second:
        client.server_time()

    assert first.value.code == "10006"
    assert FAKE_KEY not in str(first.value)
    assert "THROTTLED" in str(second.value)


# Demo read client -------------------------------------------------------------------------------


def test_demo_client_always_uses_the_guard_and_the_demo_host():
    inner = _Recorder()
    client = BybitDemoReadClient(credentials=CREDENTIALS, linear_symbols={"BTCUSDT"}, transport=inner)

    client.server_time()

    assert isinstance(client.transport, DemoOnlyTransport)
    assert urlsplit(inner.requests[0].full_url).netloc == DEMO_HOST
    assert client.base_url == f"https://{DEMO_HOST}"
    assert DEMO_HOST in repr(client) and FAKE_KEY not in repr(client)


def test_demo_client_signs_with_a_five_second_receive_window():
    inner = _Recorder(_body({"list": []}))
    client = BybitDemoReadClient(
        credentials=CREDENTIALS, linear_symbols={"BTCUSDT"}, transport=inner, clock_ms=lambda: 1_766_400_000_000
    )

    client.linear_positions_page(cursor="page-2")

    request = inner.requests[0]
    assert request.headers["X-bapi-recv-window"] == "5000"
    query = parse_qs(urlsplit(request.full_url).query)
    assert query == {"category": ["linear"], "settleCoin": ["USDT"], "limit": ["200"], "cursor": ["page-2"]}
    assert FAKE_SECRET not in str(request.headers) and FAKE_SECRET not in request.full_url


def test_demo_client_has_no_write_path():
    inner = _Recorder()
    client = BybitDemoReadClient(credentials=CREDENTIALS, linear_symbols={"BTCUSDT"}, transport=inner)

    with pytest.raises(BybitApiError):
        client._create_linear_limit_order(symbol="BTCUSDT", side="Buy", qty="1", price="1", order_link_id="a")
    with pytest.raises(BybitApiError):
        client._cancel_linear_order(symbol="BTCUSDT", order_link_id="a")

    assert inner.requests == []


def test_demo_client_reads_only_allowlisted_symbols():
    inner = _Recorder(_body({"list": []}))
    client = BybitDemoReadClient(
        credentials=CREDENTIALS, linear_symbols={"BTCUSDT", "1000PEPEUSDT"}, transport=inner
    )

    client.linear_recent_trades("1000PEPEUSDT")
    client.linear_kline_window("BTCUSDT", start_ms=0, end_ms=60_000)
    with pytest.raises(BybitApiError):
        client.linear_recent_trades("ETHUSDT")
    with pytest.raises(BybitApiError):
        client.linear_instrument_metadata("PEPEUSDT")

    assert len(inner.requests) == 2
    paths = [urlsplit(item.full_url).path for item in inner.requests]
    assert paths == ["/v5/market/recent-trade", "/v5/market/kline"]


def test_demo_client_error_text_has_no_venue_message_and_no_secret(caplog):
    inner = _Recorder(_body(ret_code=10003, ret_msg=f"API key {FAKE_KEY} is invalid; secret={FAKE_SECRET}"))
    client = BybitDemoReadClient(credentials=CREDENTIALS, linear_symbols={"BTCUSDT"}, transport=inner)

    with pytest.raises(BybitApiError) as error:
        client.account_info()

    assert str(error.value) == "Bybit API returned retCode=10003"
    assert FAKE_KEY not in caplog.text and FAKE_SECRET not in caplog.text


def test_legacy_client_keeps_its_symbol_rule_and_accepts_an_allowlist():
    legacy = BybitDemoClient(transport=lambda request, timeout: _body({}))
    with pytest.raises(BybitApiError):
        legacy.linear_ticker("ETHUSDT")

    seen = []
    allowed = BybitDemoClient(
        transport=lambda request, timeout: seen.append(request) or _body({}), linear_symbols={"ETHUSDT"}
    )
    allowed.linear_ticker("ETHUSDT")
    with pytest.raises(BybitApiError):
        allowed.linear_ticker("BTCUSDT")
    assert len(seen) == 1


# Read-only key check ----------------------------------------------------------------------------


def _reader(body: bytes) -> tuple[ReadOnlyBybitReader, _Recorder]:
    inner = _Recorder(body)
    client = BybitDemoReadClient(credentials=CREDENTIALS, linear_symbols={"BTCUSDT"}, transport=inner)
    return ReadOnlyBybitReader(client), inner


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (1, "READ_ONLY"),
        (0, "READ_WRITE"),
        *((value, None) for value in (True, False, "0", "1", 1.0, 0.0, None, 2, "missing")),
    ],
)
def test_key_access_is_known_only_from_an_exact_integer(value, expected, caplog):
    result = {"apiKey": FAKE_KEY, "userID": 987654, "ips": ["10.0.0.1"], "note": "owner note"}
    if value != "missing":
        result["readOnly"] = value
    reader, inner = _reader(_body(result))
    caplog.set_level(logging.DEBUG)

    assert read_key_access(reader) == expected

    assert urlsplit(inner.requests[0].full_url).path == "/v5/user/query-api"
    for private in (FAKE_KEY, "987654", "10.0.0.1", "owner note"):
        assert private not in caplog.text
        assert private not in repr(vars(reader))


def test_key_access_is_unknown_on_a_venue_error_or_a_failed_read(caplog):
    reader, _ = _reader(_body({"readOnly": 1}, ret_code=10003, ret_msg=FAKE_KEY))
    assert read_key_access(reader) is None

    def broken(request, timeout):
        raise OSError(FAKE_SECRET)

    client = BybitDemoReadClient(credentials=CREDENTIALS, linear_symbols={"BTCUSDT"}, transport=broken)
    assert read_key_access(ReadOnlyBybitReader(client)) is None
    assert FAKE_KEY not in caplog.text and FAKE_SECRET not in caplog.text


# Clock skew -------------------------------------------------------------------------------------


def _skew(venue_ms: int, local: list[int]) -> object:
    reader, _ = _reader(_body({"timeSecond": str(venue_ms // 1000)}, time_ms=venue_ms))
    values = iter(local)
    return measure_clock_skew(reader, local_ms=lambda: next(values))


def test_skew_is_measured_against_the_midpoint_of_send_and_receive():
    check = _skew(1_000_600, [1_000_000, 1_000_400])

    assert check.ok
    assert check.skew_ms == 400
    assert check.round_trip_ms == 400


def test_skew_over_one_second_fails():
    check = _skew(1_002_300, [1_000_000, 1_000_400])

    assert not check.ok
    assert check.reason_code == "CLOCK_SKEW_TOO_LARGE"


def test_round_trip_over_one_second_is_itself_a_failed_check():
    check = _skew(1_000_600, [1_000_000, 1_001_001])

    assert not check.ok
    assert check.reason_code == "ROUND_TRIP_TOO_LONG"


def test_skew_check_never_raises():
    def broken(request, timeout):
        raise OSError("down")

    client = BybitDemoReadClient(credentials=CREDENTIALS, linear_symbols={"BTCUSDT"}, transport=broken)
    check = measure_clock_skew(ReadOnlyBybitReader(client), local_ms=lambda: 0)

    assert not check.ok and check.reason_code == "SERVER_TIME_UNAVAILABLE"


# Source rules -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "relative",
    [
        "src/triggertrade/exchanges/bybit.py",
        "src/triggertrade/execution/bybit_canonical.py",
        "src/triggertrade/market_data/bybit_live_source.py",
    ],
)
def test_demo_modules_never_log_exception_text(relative):
    source = (ROOT / relative).read_text(encoding="utf-8")

    assert "exc_info" not in source
    assert ".exception(" not in source
