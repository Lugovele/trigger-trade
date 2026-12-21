"""Run the whole canonical chain over one captured week against the simulated exchange.

Usage:
    python -m tools.research_v2.run_canonical_chain_replay WEEK [--set SET] [--rules RULES] [--report FILE]

The command needs TRIGGERTRADE_POSTGRES_DSN of a disposable database. It creates its own schema and
removes it at the end. It opens no network connection except to that database.

Assumptions that the captured data cannot settle: venue filters were fetched after the week and are
treated as valid during it, and one-minute candles do not show the order of prices inside a minute
(the simulator takes the worse result). Simulated time stands still while the loop works, so a coin
that reopens in the same minute can still use the current cutoff; a live bot would wait for the next
one. The run checks the chain; it does not show profitability.
"""

from __future__ import annotations

import argparse
import bisect
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import functools
import hashlib
import json
import logging
import os
from pathlib import Path
import uuid

import psycopg

from triggertrade.backtest.models import HistoricalCandle
from triggertrade.execution.canonical_port import HardExecutionFacts
from triggertrade.execution.simulated_exchange import SimulatedExchange
from triggertrade.instruments.catalog import catalog_hash, instrument_from_bybit, with_catalog_hash
from triggertrade.market_data import raw_trades
from triggertrade.persistence import PostgresConnectionFactory, PostgresUnitOfWork, apply_postgres_migrations
from triggertrade.persistence.lifecycle_tranche_store import LifecycleTrancheStore
from triggertrade.services import research_backtest_execution as research
from triggertrade.services.canonical_chain import ChainConfiguration
from triggertrade.services.canonical_loop import CUTOFF, CanonicalLoop
from triggertrade.services.canonical_situation import (
    MarketInputs,
    SituationEvaluator,
    set_configuration_binding,
)


ROOT = Path(__file__).resolve().parents[2]
PHYSICAL = {
    "SUIUSDT": "SUIUSDT",
    "AVAXUSDT": "AVAXUSDT",
    "PEPEUSDT": "1000PEPEUSDT",
    "BTCUSDT": "BTCUSDT",
}
CONTEXT = "BTCUSDT"
FLOW_WINDOW = timedelta(minutes=5)


class CapturedWeek:
    """Market input source over hash-checked captured files. It never shows facts after the cutoff."""

    def __init__(self, directory: Path) -> None:
        self._manifest = json.loads((directory / "dataset_manifest.json").read_text(encoding="utf-8"))
        for item in self._manifest["files"]:
            if hashlib.sha256((ROOT / item["local_path"]).read_bytes()).hexdigest() != item["sha256"]:
                raise SystemExit(f"captured file does not match its manifest: {item['local_path']}")
        self.start = _time(self._manifest["screen_start"])
        self.end = _time(self._manifest["screen_end"])
        self._warmup = _time(self._manifest["warmup_start"])
        self.candles = {symbol: self._candles(symbol) for symbol in PHYSICAL}
        self.closes = {symbol: [item.close_time for item in self.candles[symbol]] for symbol in PHYSICAL}
        self.instruments = {symbol: self._instrument(symbol) for symbol in PHYSICAL}

    # MarketInputSource ----------------------------------------------------

    def inputs(self, *, symbol: str, cutoff: datetime) -> MarketInputs | None:
        return MarketInputs(
            candles=self.completed(symbol, cutoff),
            instrument=self.instruments[symbol],
            companion_candles={CONTEXT: self.completed(CONTEXT, cutoff)},
            companion_instruments={CONTEXT: self.instruments[CONTEXT]},
            raw_trades_pages=_LazyPage(lambda: self._trades(symbol, cutoff, "flow").response_payload),
        )

    def last_traded_price(self, *, symbol: str, cutoff: datetime):
        trades = self._trades(symbol, cutoff, "price")
        key = f"replay-price-{symbol}-{cutoff:%Y%m%dT%H%M%S}"
        return raw_trades.build_last_traded_price_response_from_raw_trades(
            logical_symbol=symbol,
            records=trades.records,
            as_of=cutoff,
            request_id=key,
            response_id=f"{key}-response",
            selection_id=f"{key}-selection",
            source_snapshot_id=f"{key}-snapshot",
            source_endpoint=f"replay-archive:{symbol}",
        ).response_payload

    # Facts ----------------------------------------------------------------

    def completed(self, symbol: str, at: datetime) -> tuple[HistoricalCandle, ...]:
        return self.candles[symbol][: bisect.bisect_right(self.closes[symbol], at)]

    def candle(self, symbol: str, opened: datetime) -> HistoricalCandle:
        item = self.candles[symbol][bisect.bisect_right(self.closes[symbol], opened)]
        if item.open_time != opened:
            raise SystemExit(f"captured candle is missing: {symbol} {opened}")
        return item

    def funding_rates(self, symbol: str) -> dict[datetime, Decimal]:
        facts = json.loads(self._file(symbol, "funding_facts").read_text(encoding="utf-8"))
        return {_time(item["funding_time"]): Decimal(str(item["funding_rate"])) for item in facts}

    def _file(self, symbol: str, kind: str, day: date | None = None) -> Path | None:
        for item in self._manifest["files"]:
            if (
                item["type"] == kind
                and item["physical_symbol"] == PHYSICAL[symbol]
                and (day is None or item["start"].startswith(day.isoformat()))
            ):
                return ROOT / item["local_path"]
        return None

    def _candles(self, symbol: str) -> tuple[HistoricalCandle, ...]:
        # Prices keep the scale of the traded contract; only the name is the logical one.
        rows = json.loads(self._file(symbol, "candles_1m").read_text(encoding="utf-8"))
        return tuple(
            HistoricalCandle(
                symbol=symbol,
                category="linear",
                timeframe="1m",
                open_time=_time(row["open_time"]),
                close_time=_time(row["close_time"]),
                **{name: Decimal(str(row[name])) for name in ("open", "high", "low", "close", "volume", "turnover")},
                completed=bool(row.get("completed", True)),
            )
            for row in rows
        )

    def _instrument(self, symbol: str):
        raw = json.loads(self._file(symbol, "instrument_metadata").read_text(encoding="utf-8"))
        instrument = instrument_from_bybit(
            raw["payload"], updated_at=self._warmup.isoformat(), source="replay_assumed_constant_venue_filters"
        )
        return with_catalog_hash(instrument, catalog_hash((instrument,)))

    @functools.lru_cache(maxsize=8)
    def _archive(self, symbol: str, day: date):
        path = self._file(symbol, "raw_trades_archive", day)
        return path and raw_trades.bybit_raw_trade_archive_manifest(
            path, logical_symbol=symbol, archive_date=day, factual_validation_status="OPERATOR_ATTESTED_COMPLETE"
        )

    def _trades(self, symbol: str, cutoff: datetime, purpose: str):
        start = cutoff - FLOW_WINDOW
        archives = {day: self._archive(symbol, day) for day in {start.date(), cutoff.date()}}
        key = f"replay-{purpose}-{symbol}-{cutoff:%Y%m%dT%H%M%S}"
        return raw_trades.build_bybit_archive_raw_trades_response(
            logical_symbol=symbol,
            range_from=start,
            range_to=cutoff,
            archive_manifests_by_date={day: item for day, item in archives.items() if item},
            request_id=key,
            response_id=f"{key}-response",
            selection_id=f"{key}-selection",
            source_snapshot_id=f"{key}-snapshot",
        )


class _LazyPage(Sequence):
    """Trades are read only when a rule asks for them; most cutoffs never do."""

    def __init__(self, load) -> None:
        self._load = functools.cache(load)

    def __len__(self) -> int:
        return 1

    def __getitem__(self, index):
        return (self._load(),)[index]


class _Heartbeats:
    def __init__(self) -> None:
        self.blocked: str | None = None

    def record_heartbeat(self, heartbeat):
        if heartbeat.status == "BLOCKED":
            self.blocked = heartbeat.detail
        return heartbeat


def replay(
    *, week: CapturedWeek, set_version: str, rules_version: str, capital: Decimal, restart_every: timedelta
) -> dict:
    dsn = os.environ["TRIGGERTRADE_POSTGRES_DSN"]
    schema = f"tt_replay_{uuid.uuid4().hex[:16]}"
    research_set = research._load_certified_research_sets()[set_version]
    rules = research._load_certified_trading_rules()[rules_version]
    symbols = tuple(
        item.symbol for item in rules.draft.coins if item.enabled and item.symbol in PHYSICAL and item.symbol != CONTEXT
    )
    venue = {
        symbol: research._research_v1_venue_facts(rules=rules, instrument=week.instruments[symbol]) for symbol in symbols
    }
    exchange = SimulatedExchange(
        instruments={symbol: _hard_facts(week.instruments[symbol]) for symbol in symbols},
        maker_fee_rate=rules.draft.maker_fee_rate,
        taker_fee_rate=rules.draft.taker_fee_rate,
        wallet_balance=capital,
        # The account existed before the first accounting day began.
        now=week.start - timedelta(days=1),
        funding_rates={symbol: week.funding_rates(symbol) for symbol in symbols},
    )
    for symbol in symbols:
        exchange.set_price(symbol=symbol, price=week.completed(symbol, week.start)[-1].close, at=week.start)
    situations = SituationEvaluator(
        research_set=research_set, trigger_rules=research._load_certified_trigger_rules(), market=week
    )
    configuration = ChainConfiguration(
        portfolio_id="portfolio-replay",
        rules=rules,
        set_binding=set_configuration_binding(research_set),
        venue_facts=venue.__getitem__,
        clock=lambda: exchange.now,
        enabled_coins=lambda: frozenset(symbols),
    )
    heartbeats = _Heartbeats()
    apply_postgres_migrations(dsn=dsn, schema=schema)
    try:
        factory = PostgresConnectionFactory(dsn=dsn, schema=schema)

        def process() -> CanonicalLoop:
            return CanonicalLoop(
                factory=factory,
                configuration=configuration,
                situations=situations,
                symbols=symbols,
                port=exchange,
                account=exchange,
                heartbeats=heartbeats,
            )

        loop, restarts, next_restart = process(), 0, week.start + restart_every
        _settle(loop)
        while exchange.now < week.end and heartbeats.blocked is None:
            opened = exchange.now
            for symbol in symbols:
                exchange.on_candle(symbol=symbol, candle=week.candle(symbol, opened))
            if exchange.now >= next_restart:
                loop, restarts, next_restart = process(), restarts + 1, next_restart + restart_every
            # Minutes without a cutoff matter only while the exchange holds something of the bot.
            if exchange.snapshot().exposures or (exchange.now - week.start) % CUTOFF == timedelta(0):
                _settle(loop)
        return _report(factory, exchange, heartbeats, capital=capital, restarts=restarts)
    finally:
        with psycopg.connect(dsn, autocommit=True) as connection:
            connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def _settle(loop: CanonicalLoop) -> None:
    quiet = 0
    while quiet < 3:
        quiet = quiet + 1 if loop.run_once().idle else 0


def _report(factory, exchange: SimulatedExchange, heartbeats: _Heartbeats, *, capital: Decimal, restarts: int) -> dict:
    with PostgresUnitOfWork(factory) as uow, uow.connection.cursor() as cursor:
        cursor.execute(
            "SELECT state_id FROM triggertrade_owner_state_records WHERE state_type = 'LIFECYCLE_TRANCHE'"
            " ORDER BY created_at, state_id"
        )
        store = LifecycleTrancheStore(uow.connection)
        ledgers = [store.get(tranche_id=row[0]).ledger for row in cursor.fetchall()]
        cursor.execute(
            "SELECT message_type, status, count(*) FROM triggertrade_outbox_messages GROUP BY 1, 2 ORDER BY 1, 2"
        )
        messages = {f"{kind}:{status}": count for kind, status, count in cursor.fetchall()}
        cursor.execute(
            "SELECT payload_json -> 'position_opportunity_state' -> 'decision' ->> 'symbol',"
            " payload_json -> 'position_opportunity_state' -> 'decision' ->> 'occurred_at',"
            " payload_json -> 'position_opportunity_state' -> 'decision' ->> 'decision',"
            " payload_json -> 'position_opportunity_state' -> 'decision' ->> 'reason_code'"
            " FROM triggertrade_owner_state_records WHERE state_type = 'position_opportunity' ORDER BY 2, 1"
        )
        decisions = [list(row) for row in cursor.fetchall()]
        cursor.execute(
            "SELECT count(*), count(DISTINCT payload_json -> 'set_result' ->> 'decision_cycle_id')"
            " FROM triggertrade_owner_state_records WHERE state_type = 'SET_RESULT'"
        )
        cycles = cursor.fetchone()
    return {
        "blocked_reason": heartbeats.blocked,
        "restarts": restarts,
        "set_results": cycles[0],
        "decision_cycles": cycles[1],
        "position_decisions": decisions,
        "create_calls_per_order": sorted(exchange.create_calls.values()),
        "tranches": [
            {
                "symbol": ledger.identity["symbol"],
                "direction": ledger.direction,
                "state": ledger.state,
                "reason": ledger.reason_code,
                "quantity": str(ledger.quantity),
                "filled": str(ledger.filled),
                "executions": [
                    [item.role.value, str(item.quantity), str(item.price), item.executed_at.isoformat()]
                    for item in ledger.executions
                ],
            }
            for ledger in ledgers
        ],
        "messages": messages,
        "wallet_change": str(exchange.wallet_balance - capital),
        "ambiguous_candles": exchange.ambiguous_candles,
    }


def _hard_facts(instrument) -> HardExecutionFacts:
    return HardExecutionFacts(
        tick_size=instrument.tick_size,
        qty_step=instrument.qty_step,
        min_order_qty=instrument.min_order_qty,
        min_notional=instrument.min_notional_value,
        max_order_qty=instrument.max_order_qty,
        max_leverage=instrument.max_leverage,
        tradeable=instrument.is_tradeable,
    )


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("week", help="directory name under runtime/data/research-v2")
    parser.add_argument("--set", default="SET-R-001-V1")
    parser.add_argument("--rules", default="TRV-R-POS-001-PR-208")
    parser.add_argument("--capital", type=Decimal, default=Decimal("1000"))
    parser.add_argument("--restart-hours", type=int, default=6, help="restart the bot process this often")
    parser.add_argument("--report", type=Path)
    options = parser.parse_args()
    logging.basicConfig(level=logging.ERROR)
    # One archive holds a whole day; consecutive cutoffs read the same one.
    raw_trades.read_bybit_public_trade_archive = functools.lru_cache(maxsize=2)(
        raw_trades.read_bybit_public_trade_archive
    )
    result = replay(
        week=CapturedWeek(ROOT / "runtime" / "data" / "research-v2" / options.week),
        set_version=options.set,
        rules_version=options.rules,
        capital=options.capital,
        restart_every=timedelta(hours=options.restart_hours),
    )
    text = json.dumps(result, indent=2, ensure_ascii=False)
    if options.report:
        options.report.write_text(text, encoding="utf-8", newline="\n")
    print(text)


if __name__ == "__main__":
    main()
