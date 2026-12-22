"""Fakes of the Stage A launcher tests: a scripted Bybit Demo venue behind the real guard, settings."""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
import json
from pathlib import Path
import time
from urllib.parse import parse_qs, urlsplit

from triggertrade.exchanges.bybit import DemoRateLimiter, demo_only_transport
from triggertrade.persistence.trading_rules_store import TradingRulesStore
from triggertrade.rules.trading import CoinRule, DirectionMode
from triggertrade.services.research_backtest_execution import _load_certified_trading_rules


FAKE_KEY = "fake-demo-key-5c1e9"
FAKE_SECRET = "fake-demo-secret-0b7a4"
COINS = ("SOLUSDT", "PEPEUSDT")
CERTIFIED_RULES = "TRV-R-POS-001-PR-208"


class FakeDemoVenue:
    """Answers every Stage A read path; `outage` paths fail like a broken network."""

    def __init__(self) -> None:
        self.read_only: object = 1
        self.margin_mode = "ISOLATED_MARGIN"
        self.position_indexes = (1, 2)
        self.skew_ms = 0
        self.outage: set[str] = set()
        self.calls: Counter[str] = Counter()
        self.methods: Counter[str] = Counter()

    def __call__(self, request, timeout):
        parts = urlsplit(request.full_url)
        query = {key: values[0] for key, values in parse_qs(parts.query).items()}
        self.methods[request.get_method()] += 1
        self.calls[parts.path] += 1
        if parts.path in self.outage or "*" in self.outage and parts.path != "/v5/market/time":
            raise OSError(f"network down; key {FAKE_KEY} secret {FAKE_SECRET}")
        now = int(time.time() * 1000) + self.skew_ms
        result = self._result(parts.path, query)
        return json.dumps({"retCode": 0, "retMsg": "OK", "result": result, "time": now}).encode()

    def _result(self, path: str, query: dict[str, str]) -> dict:
        if path == "/v5/market/time":
            return {"timeSecond": str(int(time.time()))}
        if path == "/v5/user/query-api":
            return {"readOnly": self.read_only, "apiKey": FAKE_KEY, "note": "fake"}
        if path == "/v5/account/info":
            return {"marginMode": self.margin_mode, "unifiedMarginStatus": 5}
        if path == "/v5/market/instruments-info":
            return {"list": [instrument_payload(query["symbol"])]}
        if path == "/v5/position/list":
            if "symbol" in query:
                return {
                    "list": [
                        {"symbol": query["symbol"], "positionIdx": index, "size": "0", "side": ""} for index in self.position_indexes
                    ]
                }
            return {"list": [], "nextPageCursor": ""}
        if path == "/v5/order/realtime":
            return {"list": [], "nextPageCursor": ""}
        if path == "/v5/account/wallet-balance":
            return {"list": [{"accountType": "UNIFIED", "coin": [{"coin": "USDT", "walletBalance": "1000"}]}]}
        if path == "/v5/account/transaction-log":
            return {"list": [], "nextPageCursor": ""}
        if path in {"/v5/market/kline", "/v5/market/recent-trade", "/v5/order/history", "/v5/execution/list"}:
            return {"list": []}
        raise OSError("unexpected path")


def guarded_transport(venue: FakeDemoVenue):
    """The real demo guard in front of the fake venue, without rate-limit sleeps."""

    return demo_only_transport(
        venue, limiter=DemoRateLimiter(global_interval=0.0, path_interval=0.0, sleep=lambda seconds: None)
    )


def instrument_payload(symbol: str) -> dict:
    return {
        "symbol": symbol,
        "contractType": "LinearPerpetual",
        "status": "Trading",
        "baseCoin": symbol.removesuffix("USDT"),
        "quoteCoin": "USDT",
        "settleCoin": "USDT",
        "priceScale": "4",
        "priceFilter": {"tickSize": "0.0001"},
        "lotSizeFilter": {
            "qtyStep": "0.1",
            "minOrderQty": "0.1",
            "maxOrderQty": "100000",
            "minNotionalValue": "5",
            "maxMktOrderQty": "50000",
        },
        "leverageFilter": {"minLeverage": "1", "maxLeverage": "50", "leverageStep": "0.01"},
    }


def write_rules(db_path: Path, *, coins=COINS, direction=DirectionMode.LONG_SHORT, extra_enabled=()):
    """A current rules version (certified draft, fewer coins) in a temporary settings database."""

    draft = _load_certified_trading_rules()[CERTIFIED_RULES].draft
    rules = [CoinRule(symbol=symbol, enabled=True) for symbol in ("BTCUSDT", *coins)]
    draft = replace(draft, coins=tuple(rules), direction_mode=direction)
    store = TradingRulesStore(db_path)
    current = store.bootstrap_initial(draft, created_at="2026-12-22T00:00:00+00:00", created_source="test")
    if extra_enabled:
        later = replace(draft, coins=(*draft.coins, *(CoinRule(symbol=item, enabled=True) for item in extra_enabled)))
        current = store.create_next_version(
            later,
            created_from_version_id=current.rules_version_id,
            created_source="test",
            change_summary="test",
            created_at="2026-12-22T00:01:00+00:00",
        )
    return current


def demo_env(db_path: Path, **overrides) -> dict[str, str]:
    env = {
        "TRIGGERTRADE_CANONICAL_CHAIN_DEMO": "enabled",
        "TRIGGERTRADE_BYBIT_ENV": "demo",
        "BYBIT_BASE_URL": "https://api-demo.bybit.com",
        "TRIGGERTRADE_MARKET": "linear",
        "TRIGGERTRADE_CATEGORY": "linear",
        "TRIGGERTRADE_EXECUTION_VENUE": "bybit_demo_futures",
        "BYBIT_API_KEY": FAKE_KEY,
        "BYBIT_API_SECRET": FAKE_SECRET,
        "TRIGGERTRADE_POSTGRES_DSN": "postgresql://unit-test-host.invalid/none",
        "TRIGGERTRADE_CANONICAL_POSTGRES_SCHEMA": "tt_canonical_unit",
        "TRIGGERTRADE_RUNTIME_DB_PATH": str(db_path),
    }
    env.update(overrides)
    return {key: value for key, value in env.items() if value is not None}
