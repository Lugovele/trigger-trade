"""Read-only Bybit Demo REST client."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
import hmac
import json
import random
import re
import ssl
import threading
import time
from typing import Any, Callable
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import (
    HTTPRedirectHandler,
    HTTPSHandler,
    OpenerDirector,
    ProxyHandler,
    Request,
    build_opener,
    urlopen,
)

from triggertrade.config import ApiCredentials, BybitConfig


class BybitApiError(RuntimeError):
    """Raised for sanitized Bybit API failures."""

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class BybitResponse:
    ret_code: int
    ret_msg: str
    result: dict[str, Any]
    time: str | None = None


HttpTransport = Callable[[Request, int], bytes]


class DemoTransportError(OSError):
    """A refused or failed demo request. Its text is a fixed reason code, never venue data."""

    def __init__(self, safe_reason: str, *, http_status: int | None = None) -> None:
        super().__init__(safe_reason)
        self.safe_reason = safe_reason
        self.http_status = http_status


class BybitDemoClient:
    """Minimal Bybit Demo spot/account client with a narrow endpoint allowlist."""

    _WALLET_BALANCE_PATH = "/v5/account/wallet-balance"
    _ORDER_CREATE_PATH = "/v5/order/create"
    _ORDER_CANCEL_PATH = "/v5/order/cancel"
    _ORDER_REALTIME_PATH = "/v5/order/realtime"
    _ORDER_HISTORY_PATH = "/v5/order/history"
    _EXECUTION_LIST_PATH = "/v5/execution/list"
    _POSITION_LIST_PATH = "/v5/position/list"
    _SIGNED_GET_ALLOWLIST = frozenset(
        {
            _WALLET_BALANCE_PATH,
            _ORDER_REALTIME_PATH,
            _ORDER_HISTORY_PATH,
            _EXECUTION_LIST_PATH,
            _POSITION_LIST_PATH,
        }
    )
    _SIGNED_POST_ALLOWLIST = frozenset(
        {
            _ORDER_CREATE_PATH,
            _ORDER_CANCEL_PATH,
        }
    )

    # Legacy error text keeps a sanitized retMsg; the demo read client drops it.
    _INCLUDE_RET_MSG = True

    def __init__(
        self,
        config: BybitConfig | None = None,
        credentials: ApiCredentials | None = None,
        transport: HttpTransport | None = None,
        clock_ms: Callable[[], int] | None = None,
        public_kline_capture: Callable[[str, bytes, datetime], None] | None = None,
        receipt_clock: Callable[[], datetime] | None = None,
        linear_symbols: Iterable[str] | None = None,
    ) -> None:
        self._config = config or BybitConfig()
        self._credentials = credentials
        self._transport = transport or _urlopen_transport
        self._clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self._public_kline_capture = public_kline_capture
        self._receipt_clock = receipt_clock or (lambda: datetime.now(UTC))
        # None keeps the legacy rule (only BTCUSDT); otherwise exactly these physical symbols.
        self._linear_symbols = (
            None if linear_symbols is None else frozenset(item.strip().upper() for item in linear_symbols)
        )

    @property
    def base_url(self) -> str:
        return self._config.base_url

    def public_connectivity(self) -> BybitResponse:
        return self._public_get("/v5/market/time")

    def instrument_metadata(self, symbol: str = "BTCUSDT") -> BybitResponse:
        return self._public_get(
            "/v5/market/instruments-info",
            {"category": "spot", "symbol": _spot_symbol(symbol)},
        )

    def linear_instrument_metadata(self, symbol: str = "BTCUSDT") -> BybitResponse:
        return self._public_get(
            "/v5/market/instruments-info",
            {"category": "linear", "symbol": self._linear_public(symbol)},
        )

    def linear_instruments_info(self, *, cursor: str | None = None, limit: int = 1000) -> BybitResponse:
        query = {"category": "linear", "limit": str(limit)}
        if cursor:
            query["cursor"] = cursor
        return self._public_get("/v5/market/instruments-info", query)

    def ticker(self, symbol: str = "BTCUSDT") -> BybitResponse:
        return self._public_get(
            "/v5/market/tickers",
            {"category": "spot", "symbol": _spot_symbol(symbol)},
        )

    def linear_ticker(self, symbol: str = "BTCUSDT") -> BybitResponse:
        return self._public_get(
            "/v5/market/tickers",
            {"category": "linear", "symbol": self._linear(symbol)},
        )

    def recent_candles(
        self,
        symbol: str = "BTCUSDT",
        interval: str = "1",
        limit: int = 3,
    ) -> BybitResponse:
        return self._public_get(
            "/v5/market/kline",
            {
                "category": "spot",
                "symbol": _spot_symbol(symbol),
                "interval": interval,
                "limit": str(limit),
            },
        )

    def linear_recent_candles(
        self,
        symbol: str = "BTCUSDT",
        interval: str = "1",
        limit: int = 3,
    ) -> BybitResponse:
        return self._public_get(
            "/v5/market/kline",
            {
                "category": "linear",
                "symbol": self._linear(symbol),
                "interval": interval,
                "limit": str(limit),
            },
        )

    def linear_historical_candles(
        self,
        symbol: str = "BTCUSDT",
        interval: str = "1",
        start_ms: int | None = None,
        end_ms: int | None = None,
        limit: int = 200,
    ) -> BybitResponse:
        query = {
            "category": "linear",
            "symbol": self._linear(symbol),
            "interval": interval,
            "limit": str(limit),
        }
        if start_ms is not None:
            query["start"] = str(start_ms)
        if end_ms is not None:
            query["end"] = str(end_ms)
        return self._public_get("/v5/market/kline", query)

    def wallet_balance(self, account_type: str = "UNIFIED") -> BybitResponse:
        if self._credentials is None:
            raise BybitApiError("Bybit credentials are required for private connectivity")
        normalized_account = account_type.strip().upper()
        if normalized_account not in self._config.account_types:
            allowed = ", ".join(self._config.account_types)
            raise BybitApiError(f"unsupported Bybit account type; expected one of: {allowed}")
        return self._private_get_wallet_balance({"accountType": normalized_account})

    def linear_position_list(self, symbol: str = "BTCUSDT") -> BybitResponse:
        return self._private_get(
            self._POSITION_LIST_PATH,
            {
                "category": "linear",
                "symbol": self._linear(symbol),
            },
        )

    def _create_spot_limit_order(
        self,
        *,
        symbol: str,
        side: str,
        qty: str,
        price: str,
        order_link_id: str,
    ) -> BybitResponse:
        _validate_order_link_id(order_link_id)
        body = {
            "category": "spot",
            "symbol": _spot_symbol(symbol),
            "side": side,
            "orderType": "Limit",
            "qty": qty,
            "price": price,
            "timeInForce": "PostOnly",
            "isLeverage": 0,
            "orderFilter": "Order",
            "orderLinkId": order_link_id,
        }
        return self._private_post(self._ORDER_CREATE_PATH, body)

    def _create_linear_limit_order(
        self,
        *,
        symbol: str,
        side: str,
        qty: str,
        price: str,
        order_link_id: str,
        reduce_only: bool = False,
    ) -> BybitResponse:
        _validate_order_link_id(order_link_id)
        body = {
            "category": "linear",
            "symbol": self._linear(symbol),
            "side": side,
            "orderType": "Limit",
            "qty": qty,
            "price": price,
            "timeInForce": "PostOnly",
            "reduceOnly": reduce_only,
            "orderLinkId": order_link_id,
        }
        return self._private_post(self._ORDER_CREATE_PATH, body)

    def _get_spot_order_realtime(self, symbol: str, order_link_id: str) -> BybitResponse:
        _validate_order_link_id(order_link_id)
        return self._private_get(
            self._ORDER_REALTIME_PATH,
            {
                "category": "spot",
                "symbol": _spot_symbol(symbol),
                "orderLinkId": order_link_id,
                "orderFilter": "Order",
            },
        )

    def _get_linear_order_realtime(self, symbol: str, order_link_id: str) -> BybitResponse:
        _validate_order_link_id(order_link_id)
        return self._private_get(
            self._ORDER_REALTIME_PATH,
            {
                "category": "linear",
                "symbol": self._linear(symbol),
                "orderLinkId": order_link_id,
            },
        )

    def _get_spot_order_history(self, symbol: str, order_link_id: str) -> BybitResponse:
        _validate_order_link_id(order_link_id)
        return self._private_get(
            self._ORDER_HISTORY_PATH,
            {
                "category": "spot",
                "symbol": _spot_symbol(symbol),
                "orderLinkId": order_link_id,
                "orderFilter": "Order",
            },
        )

    def _get_linear_order_history(self, symbol: str, order_link_id: str) -> BybitResponse:
        _validate_order_link_id(order_link_id)
        return self._private_get(
            self._ORDER_HISTORY_PATH,
            {
                "category": "linear",
                "symbol": self._linear(symbol),
                "orderLinkId": order_link_id,
            },
        )

    def _get_linear_executions(self, symbol: str, order_link_id: str) -> BybitResponse:
        _validate_order_link_id(order_link_id)
        return self._private_get(
            self._EXECUTION_LIST_PATH,
            {
                "category": "linear",
                "symbol": self._linear(symbol),
                "orderLinkId": order_link_id,
            },
        )

    def _cancel_spot_order(self, *, symbol: str, order_link_id: str) -> BybitResponse:
        _validate_order_link_id(order_link_id)
        return self._private_post(
            self._ORDER_CANCEL_PATH,
            {
                "category": "spot",
                "symbol": _spot_symbol(symbol),
                "orderLinkId": order_link_id,
                "orderFilter": "Order",
            },
        )

    def _cancel_linear_order(self, *, symbol: str, order_link_id: str) -> BybitResponse:
        _validate_order_link_id(order_link_id)
        return self._private_post(
            self._ORDER_CANCEL_PATH,
            {
                "category": "linear",
                "symbol": self._linear(symbol),
                "orderLinkId": order_link_id,
            },
        )

    def _linear(self, symbol: str) -> str:
        if self._linear_symbols is None:
            return _linear_symbol(symbol)
        normalized = symbol.strip().upper()
        if normalized not in self._linear_symbols:
            raise BybitApiError("linear symbol is not in the configured allowlist")
        return normalized

    def _linear_public(self, symbol: str) -> str:
        if self._linear_symbols is None:
            return _linear_public_symbol(symbol)
        return self._linear(symbol)

    def _public_get(
        self,
        path: str,
        query: dict[str, str] | None = None,
    ) -> BybitResponse:
        request = Request(self._url(path, query), method="GET")
        return self._send(request)

    def _private_get_wallet_balance(self, query: dict[str, str]) -> BybitResponse:
        return self._private_get(self._WALLET_BALANCE_PATH, query)

    def _private_get(self, path: str, query: dict[str, str]) -> BybitResponse:
        if path not in self._SIGNED_GET_ALLOWLIST:
            raise BybitApiError("private GET endpoint is not allowlisted")
        if self._credentials is None:
            raise BybitApiError("Bybit credentials are required for private connectivity")
        query_string = urlencode(query)
        headers = self._signed_headers(query_string)
        request = Request(
            self._url(path, query),
            headers=headers,
            method="GET",
        )
        return self._send(request)

    def _private_post(self, path: str, body: dict[str, Any]) -> BybitResponse:
        if path not in self._SIGNED_POST_ALLOWLIST:
            raise BybitApiError("private POST endpoint is not allowlisted")
        if self._credentials is None:
            raise BybitApiError("Bybit credentials are required for private connectivity")
        body_json = json.dumps(body, separators=(",", ":"))
        headers = self._signed_headers(body_json)
        headers["Content-Type"] = "application/json"
        request = Request(
            self._url(path),
            data=body_json.encode("utf-8"),
            headers=headers,
            method="POST",
        )
        return self._send(request)

    def _signed_headers(self, payload: str) -> dict[str, str]:
        if self._credentials is None:
            raise BybitApiError("Bybit credentials are required for private connectivity")
        timestamp = str(self._clock_ms())
        recv_window = str(self._config.recv_window_ms)
        signature = _sign_request(
            timestamp=timestamp,
            api_key=self._credentials.api_key,
            recv_window=recv_window,
            payload=payload,
            api_secret=self._credentials.api_secret,
        )
        return {
            "X-BAPI-API-KEY": self._credentials.api_key,
            "X-BAPI-SIGN": signature,
            "X-BAPI-SIGN-TYPE": "2",
            "X-BAPI-TIMESTAMP": timestamp,
            "X-BAPI-RECV-WINDOW": recv_window,
        }

    def _send(self, request: Request) -> BybitResponse:
        capture_linear_kline = False
        if self._public_kline_capture is not None:
            parsed_url = urlsplit(request.full_url)
            query = parse_qs(parsed_url.query)
            capture_linear_kline = (parsed_url.path == "/v5/market/kline" and
                                    query.get("category") == ["linear"] and
                                    query.get("interval") == ["1"])
        try:
            payload = self._transport(request, 10)
            if capture_linear_kline:
                # Timestamp immediately after IO, before JSON parsing. The
                # hook receives public kline bytes, never private APIs.
                received_at = self._receipt_clock()
                self._public_kline_capture(request.full_url, payload, received_at)
        except HTTPError as exc:
            raise BybitApiError(f"Bybit API HTTP error: {exc.code}") from exc
        except DemoTransportError as exc:
            raise BybitApiError(f"Bybit API request failed: {exc.safe_reason}", code=exc.safe_reason) from None
        except OSError as exc:
            raise BybitApiError(f"Bybit API request failed: {exc.__class__.__name__}") from exc

        try:
            raw = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BybitApiError("Bybit API returned an invalid JSON payload") from exc

        response = BybitResponse(
            ret_code=int(raw.get("retCode", -1)),
            ret_msg=str(raw.get("retMsg", "")),
            result=raw.get("result") or {},
            time=None if raw.get("time") in {None, ""} else str(raw.get("time")),
        )
        if response.ret_code != 0:
            if not self._INCLUDE_RET_MSG:
                raise BybitApiError(f"Bybit API returned retCode={response.ret_code}", code=str(response.ret_code))
            message = _sanitize_error_message(response.ret_msg)
            raise BybitApiError(
                f"Bybit API returned retCode={response.ret_code}: {message}",
                code=str(response.ret_code),
            )
        return response

    def _url(self, path: str, query: dict[str, str] | None = None) -> str:
        url = f"{self._config.base_url}{path}"
        if query:
            url = f"{url}?{urlencode(query)}"
        return url


def _sign_get_request(
    *,
    timestamp: str,
    api_key: str,
    recv_window: str,
    query_string: str,
    api_secret: str,
) -> str:
    return _sign_request(
        timestamp=timestamp,
        api_key=api_key,
        recv_window=recv_window,
        payload=query_string,
        api_secret=api_secret,
    )


def _sign_request(
    *,
    timestamp: str,
    api_key: str,
    recv_window: str,
    payload: str,
    api_secret: str,
) -> str:
    raw = f"{timestamp}{api_key}{recv_window}{payload}"
    return hmac.new(api_secret.encode("utf-8"), raw.encode("utf-8"), sha256).hexdigest()


def parse_wallet_balance(result: dict[str, Any]) -> dict[str, Decimal]:
    balances: dict[str, Decimal] = {}
    for account in result.get("list") or []:
        for coin in account.get("coin") or []:
            name = coin.get("coin")
            wallet_balance = coin.get("walletBalance")
            if name and wallet_balance is not None:
                balances[str(name)] = Decimal(str(wallet_balance))
    return balances


def _spot_symbol(symbol: str) -> str:
    normalized = symbol.strip().upper()
    if normalized != "BTCUSDT":
        raise BybitApiError("this integration slice supports only spot BTCUSDT")
    return normalized


def _linear_public_symbol(symbol: str) -> str:
    normalized = symbol.strip().upper()
    if not normalized.endswith("USDT") or not normalized.removesuffix("USDT").isalnum():
        raise BybitApiError("linear public market data requires a USDT symbol")
    return normalized


def _linear_symbol(symbol: str) -> str:
    normalized = symbol.strip().upper()
    if normalized != "BTCUSDT":
        raise BybitApiError("this integration slice supports only linear BTCUSDT perpetual")
    return normalized


def _validate_order_link_id(order_link_id: str) -> None:
    if not order_link_id:
        raise BybitApiError("orderLinkId is required")
    if len(order_link_id) > 36:
        raise BybitApiError("orderLinkId must be no longer than 36 characters")
    allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_")
    if any(char not in allowed for char in order_link_id):
        raise BybitApiError("orderLinkId contains unsupported characters")


def _sanitize_error_message(message: str) -> str:
    text = (message or "unspecified error").strip()
    sensitive = r"api[-_ ]?key|api[-_ ]?secret|authorization|signature|token|cookie|password"
    text = re.sub(rf"(?i)\b({sensitive})\b\s*[:=]\s*[^,\s;]+", r"\1=<redacted>", text)
    return text[:240]


def _urlopen_transport(request: Request, timeout: int) -> bytes:
    with urlopen(request, timeout=timeout) as response:
        return response.read()


# Demo-only read path ------------------------------------------------------------------------
#
# The canonical chain reads the Bybit Demo account through this path only. The guard below
# refuses, before any socket opens, every request that is not a GET to an allowlisted path on
# the demo host. Redirects are never followed, environment proxies are ignored and TLS uses the
# default verifying context. Error text carries fixed reason codes only: no URL, header, Location
# or response body reaches an exception message.

DEMO_HOST = "api-demo.bybit.com"
DEMO_BASE_URL = f"https://{DEMO_HOST}"
DEMO_RECV_WINDOW_MS = 5000
DEMO_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
DEMO_RATE_LIMIT_RET_CODE = 10006
DEMO_GET_PATHS = frozenset(
    {
        "/v5/market/time",
        "/v5/market/instruments-info",
        "/v5/market/kline",
        "/v5/market/recent-trade",
        "/v5/account/wallet-balance",
        "/v5/account/transaction-log",
        "/v5/account/info",
        "/v5/user/query-api",
        "/v5/order/realtime",
        "/v5/order/history",
        "/v5/execution/list",
        "/v5/position/list",
    }
)
_THROTTLE_HTTP_STATUSES = frozenset({403, 429})
_FORBIDDEN_URL_CHARACTERS = frozenset("#\\ \t\r\n")


class _RefuseRedirects(HTTPRedirectHandler):
    """Every 3xx is a failed read: no second request, so the key headers never go elsewhere."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001 - urllib signature
        if fp is not None:
            fp.close()
        raise DemoTransportError("REDIRECT_REFUSED", http_status=code)


def build_demo_opener(*extra_handlers: Any) -> OpenerDirector:
    """Opener without environment proxies, without redirects and with verifying TLS."""

    return build_opener(
        ProxyHandler({}),
        _RefuseRedirects(),
        HTTPSHandler(context=ssl.create_default_context()),
        *extra_handlers,
    )


class DemoUrlopenTransport:
    """Network transport of the demo path; reads at most one byte more than the body cap."""

    def __init__(self, opener: OpenerDirector | None = None) -> None:
        self._opener = opener or build_demo_opener()

    def __call__(self, request: Request, timeout: int) -> bytes:
        with self._opener.open(request, timeout=timeout) as response:
            return response.read(DEMO_MAX_RESPONSE_BYTES + 1)


class DemoRateLimiter:
    """Client-side spacing per path with a global ceiling, and backoff with jitter after throttling.

    The defaults stay well below Bybit's published limits (600 requests per 5 s per IP and the
    per-endpoint UID limits of the private paths). While a backoff runs every request is refused
    without a socket; the caller sees a failed read (missing facts), never a venue answer.
    """

    def __init__(
        self,
        *,
        global_interval: float = 0.05,
        path_interval: float = 0.1,
        backoff_base: float = 2.0,
        backoff_cap: float = 300.0,
        max_wait: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        self._global_interval = global_interval
        self._path_interval = path_interval
        self._backoff_base = backoff_base
        self._backoff_cap = backoff_cap
        self._max_wait = max_wait
        self._clock = clock
        self._sleep = sleep
        self._jitter = jitter
        self._lock = threading.Lock()
        self._next_global = 0.0
        self._next_path: dict[str, float] = {}
        self._backoff_until = 0.0
        self._strikes = 0

    @property
    def in_backoff(self) -> bool:
        return self._clock() < self._backoff_until

    def acquire(self, path: str) -> bool:
        with self._lock:
            now = self._clock()
            if now < self._backoff_until:
                return False
            ready = max(self._next_global, self._next_path.get(path, 0.0), now)
            if ready - now > self._max_wait:
                return False
            self._next_global = ready + self._global_interval
            self._next_path[path] = ready + self._path_interval
        if ready > now:
            self._sleep(ready - now)
        return True

    def penalize(self) -> float:
        with self._lock:
            self._strikes += 1
            delay = min(self._backoff_base * 2 ** (self._strikes - 1), self._backoff_cap)
            delay += self._jitter() * self._backoff_base
            self._backoff_until = max(self._backoff_until, self._clock() + delay)
            return delay

    def succeeded(self) -> None:
        with self._lock:
            self._strikes = 0


@dataclass(frozen=True)
class DemoTransportCounters:
    get_calls: int
    post_calls: int
    other_method_calls: int
    refused: int
    throttled: int
    failed: int
    sent_by_path: dict[str, int] = field(default_factory=dict)


class DemoOnlyTransport:
    """Guard in front of the demo transport. GET to allowlisted demo paths only."""

    def __init__(self, inner: HttpTransport | None = None, *, limiter: DemoRateLimiter | None = None) -> None:
        self._inner = inner or DemoUrlopenTransport()
        self._limiter = limiter or DemoRateLimiter()
        self._lock = threading.Lock()
        self._methods: Counter[str] = Counter()
        self._sent: Counter[str] = Counter()
        self._refused = 0
        self._throttled = 0
        self._failed = 0

    @property
    def limiter(self) -> DemoRateLimiter:
        return self._limiter

    def counters(self) -> DemoTransportCounters:
        with self._lock:
            return DemoTransportCounters(
                get_calls=self._methods["GET"],
                post_calls=sum(count for name, count in self._methods.items() if name.upper() == "POST"),
                other_method_calls=sum(
                    count for name, count in self._methods.items() if name != "GET" and name.upper() != "POST"
                ),
                refused=self._refused,
                throttled=self._throttled,
                failed=self._failed,
                sent_by_path=dict(self._sent),
            )

    def __call__(self, request: Request, timeout: int) -> bytes:
        method = str(request.get_method() or "")
        with self._lock:
            self._methods[method] += 1
        path = _demo_guarded_path(request, method)
        if path is None:
            self._count("refused")
            raise DemoTransportError("REQUEST_NOT_ALLOWED")
        if not self._limiter.acquire(path):
            self._count("throttled")
            raise DemoTransportError("THROTTLED")
        with self._lock:
            self._sent[path] += 1
        try:
            body = self._inner(request, timeout)
        except DemoTransportError as exc:
            self._fail(exc.http_status)
            raise DemoTransportError(exc.safe_reason, http_status=exc.http_status) from None
        except HTTPError as exc:
            status = int(exc.code or 0)
            _close_quietly(exc)
            self._fail(status)
            reason = "REDIRECT_REFUSED" if 300 <= status < 400 else f"HTTP_{status}"
            raise DemoTransportError(reason, http_status=status) from None
        except OSError as exc:
            self._fail(None)
            raise DemoTransportError(f"NETWORK_{type(exc).__name__}") from None
        except Exception:  # noqa: BLE001 - nothing of an unexpected failure may leave as text.
            self._fail(None)
            raise DemoTransportError("TRANSPORT_FAILURE") from None
        if not isinstance(body, (bytes, bytearray)) or len(body) > DEMO_MAX_RESPONSE_BYTES:
            self._fail(None)
            raise DemoTransportError("RESPONSE_TOO_LARGE" if isinstance(body, (bytes, bytearray)) else "BAD_BODY")
        if _is_rate_limited_body(bytes(body)):
            self._limiter.penalize()
            self._count("throttled")
            self._count("failed")
        else:
            self._limiter.succeeded()
        return bytes(body)

    def _count(self, name: str) -> None:
        with self._lock:
            setattr(self, f"_{name}", getattr(self, f"_{name}") + 1)

    def _fail(self, http_status: int | None) -> None:
        self._count("failed")
        if http_status in _THROTTLE_HTTP_STATUSES:
            self._limiter.penalize()
            self._count("throttled")


def demo_only_transport(
    inner: HttpTransport | None = None, *, limiter: DemoRateLimiter | None = None
) -> DemoOnlyTransport:
    """Wrap `inner` (default: the no-redirect, no-proxy network transport) in the demo guard."""

    return DemoOnlyTransport(inner, limiter=limiter)


def _demo_guarded_path(request: Request, method: str) -> str | None:
    if method != "GET" or request.data is not None:
        return None
    url = request.full_url
    if not isinstance(url, str) or any(char in _FORBIDDEN_URL_CHARACTERS for char in url):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme != "https" or parts.netloc.lower() != DEMO_HOST or parts.fragment:
        return None
    if str(request.host or "").lower() != DEMO_HOST:
        return None
    if request.get_header("Host") is not None:
        return None
    path = parts.path
    if "%" in path or ".." in path or path not in DEMO_GET_PATHS:
        return None
    return path


def _is_rate_limited_body(body: bytes) -> bool:
    if str(DEMO_RATE_LIMIT_RET_CODE).encode() not in body:
        return False
    try:
        raw = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    return isinstance(raw, dict) and str(raw.get("retCode")) == str(DEMO_RATE_LIMIT_RET_CODE)


def _close_quietly(exc: HTTPError) -> None:
    try:
        exc.close()
    except Exception:  # noqa: BLE001 - closing a failed response must not raise.
        pass


class BybitDemoReadClient(BybitDemoClient):
    """Signed and public reads of the Bybit Demo account for the canonical chain.

    It has no write path: `_private_post` always refuses, and the transport is always the demo
    guard, which refuses anything but GET. The base URL is the module constant, never a config
    value or an environment override, and signed GETs use a receive window of 5 s.
    """

    _SIGNED_GET_ALLOWLIST = BybitDemoClient._SIGNED_GET_ALLOWLIST | frozenset(
        {
            "/v5/account/transaction-log",
            "/v5/account/info",
            "/v5/user/query-api",
        }
    )
    _SIGNED_POST_ALLOWLIST = frozenset()
    _INCLUDE_RET_MSG = False

    def __init__(
        self,
        *,
        credentials: ApiCredentials | None,
        linear_symbols: Iterable[str],
        transport: HttpTransport | None = None,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        symbols = frozenset(item.strip().upper() for item in linear_symbols)
        if not symbols:
            raise BybitApiError("the demo read client needs a linear symbol allowlist")
        guarded = transport if isinstance(transport, DemoOnlyTransport) else demo_only_transport(transport)
        super().__init__(
            config=BybitConfig(base_url=DEMO_BASE_URL, recv_window_ms=DEMO_RECV_WINDOW_MS, account_types=("UNIFIED",)),
            credentials=credentials,
            transport=guarded,
            clock_ms=clock_ms,
            linear_symbols=symbols,
        )
        self._guard = guarded

    def __repr__(self) -> str:
        return f"{type(self).__name__}(host={DEMO_HOST!r})"

    @property
    def base_url(self) -> str:
        return DEMO_BASE_URL

    @property
    def transport(self) -> DemoOnlyTransport:
        return self._guard

    @property
    def linear_symbols(self) -> frozenset[str]:
        return self._linear_symbols or frozenset()

    def server_time(self) -> BybitResponse:
        return self.public_connectivity()

    def linear_recent_trades(self, symbol: str, *, limit: int = 1000) -> BybitResponse:
        return self._public_get(
            "/v5/market/recent-trade",
            {"category": "linear", "symbol": self._linear(symbol), "limit": str(int(limit))},
        )

    def linear_kline_window(self, symbol: str, *, start_ms: int, end_ms: int, limit: int = 1000) -> BybitResponse:
        return self._public_get(
            "/v5/market/kline",
            {
                "category": "linear",
                "symbol": self._linear(symbol),
                "interval": "1",
                "start": str(int(start_ms)),
                "end": str(int(end_ms)),
                "limit": str(int(limit)),
            },
        )

    def account_info(self) -> BybitResponse:
        return self._private_get("/v5/account/info", {})

    def api_key_info(self) -> BybitResponse:
        return self._private_get("/v5/user/query-api", {})

    def usdt_wallet_balance(self) -> BybitResponse:
        return self._private_get(self._WALLET_BALANCE_PATH, {"accountType": "UNIFIED", "coin": "USDT"})

    def transaction_log_page(
        self, *, start_ms: int, end_ms: int, cursor: str | None = None, limit: int = 50
    ) -> BybitResponse:
        query = {
            "accountType": "UNIFIED",
            "currency": "USDT",
            "startTime": str(int(start_ms)),
            "endTime": str(int(end_ms)),
            "limit": str(int(limit)),
        }
        if cursor:
            query["cursor"] = cursor
        return self._private_get("/v5/account/transaction-log", query)

    def linear_open_orders_page(self, *, cursor: str | None = None, limit: int = 50) -> BybitResponse:
        query = {"category": "linear", "settleCoin": "USDT", "limit": str(int(limit))}
        if cursor:
            query["cursor"] = cursor
        return self._private_get(self._ORDER_REALTIME_PATH, query)

    def linear_positions_page(self, *, cursor: str | None = None, limit: int = 200) -> BybitResponse:
        query = {"category": "linear", "settleCoin": "USDT", "limit": str(int(limit))}
        if cursor:
            query["cursor"] = cursor
        return self._private_get(self._POSITION_LIST_PATH, query)

    def linear_order_realtime(self, symbol: str, order_link_id: str) -> BybitResponse:
        return self._get_linear_order_realtime(symbol, order_link_id)

    def linear_order_history(self, symbol: str, order_link_id: str) -> BybitResponse:
        return self._get_linear_order_history(symbol, order_link_id)

    def linear_executions(
        self,
        symbol: str,
        *,
        order_link_id: str | None = None,
        start_ms: int | None = None,
        end_ms: int | None = None,
        cursor: str | None = None,
        limit: int = 100,
    ) -> BybitResponse:
        query = {"category": "linear", "symbol": self._linear(symbol), "limit": str(int(limit))}
        if order_link_id is not None:
            _validate_order_link_id(order_link_id)
            query["orderLinkId"] = order_link_id
        if start_ms is not None:
            query["startTime"] = str(int(start_ms))
        if end_ms is not None:
            query["endTime"] = str(int(end_ms))
        if cursor:
            query["cursor"] = cursor
        return self._private_get(self._EXECUTION_LIST_PATH, query)

    def _private_post(self, path: str, body: dict[str, Any]) -> BybitResponse:
        raise BybitApiError("the demo read client has no write path")

    def _url(self, path: str, query: dict[str, str] | None = None) -> str:
        url = f"{DEMO_BASE_URL}{path}"
        if query:
            url = f"{url}?{urlencode(query)}"
        return url
