"""Stage A launcher of the canonical chain on Bybit Demo: observe-only.

    python -m triggertrade.services.canonical_demo_runtime --bybit-demo --observe-only [--once]

Also the process role `canonical-chain-demo` (services/process_roles.py), which uses the same builder.
Plan: docs/architecture/CANONICAL_DEMO_RUNTIME_PLAN_V1.md section 2.5.

No create or cancel call can leave the process: the loop runs with `entries_enabled=False`, the
port has no write path, the transport refuses everything but GET to the demo host, no conformance
report enables exposure changes. The key may be read-only or read-write (owner decision); which one
is logged.

The process refuses to start unless every check passes, owns its PostgreSQL schema through an
advisory lock (lost lock: the process stops and never takes it again), pins the trading rules
version current at start and reads only the coin switches of the current version each cycle.

Logging: failures by type and place only (`describe_failure`); nothing of the environment, the
configuration, credentials, response bodies or exception messages is logged.
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
import logging
import signal
import threading
from typing import Any

from triggertrade.config import ConfigError, TradingMode, load_bybit_credentials, load_config
from triggertrade.exchanges.bybit import BybitDemoReadClient, HttpTransport
from triggertrade.execution.bybit_canonical import (
    BybitCanonicalPort,
    BybitVenueFactsCache,
    ReadOnlyBybitReader,
    measure_clock_skew,
    read_key_access,
    research_v1_venue_facts_builder,
)
from triggertrade.market_data.bybit_live_source import CONTEXT_SYMBOL, BybitLiveMarketSource
from triggertrade.market_data.raw_trades import instrument_symbol_for_logical_symbol
from triggertrade.persistence import RuntimeHeartbeat
from triggertrade.persistence.postgres import PostgresConnectionFactory, apply_postgres_migrations
from triggertrade.persistence.postgres_runtime_store import PostgresRuntimeStore
from triggertrade.rules.trading import DirectionMode
from triggertrade.services.canonical_execution import describe_failure
from triggertrade.services.canonical_schema_ownership import (
    CanonicalSchemaLock,
    canonical_schema_from_env,
    claim_canonical_schema,
)


_LOGGER = logging.getLogger(__name__)

DEMO_ENABLE_ENV = "TRIGGERTRADE_CANONICAL_CHAIN_DEMO"
DEMO_ENABLE_VALUE = "enabled"
STAGE_A_SET_VERSION = "SET-R-001-V1"
PORTFOLIO_ID = "portfolio-bybit-demo"
LAUNCHER_COMPONENT = "canonical_chain_demo"
CYCLE_PAUSE_SECONDS = 2.0
READ_PAUSE_SECONDS = 1.0
# Stage A. Cross margin and one-way mode are accepted only while entries are off: grant facts
# describe isolated margin and hedge mode.
ENTRIES_ENABLED = False
KEY_RECHECK = timedelta(hours=1)

EXIT_OK = 0
EXIT_REFUSED = 2
EXIT_STOPPED = 3


class CanonicalDemoRefused(ConfigError):
    """The launcher refuses to start. The text holds a reason code and fixed words only."""

    def __init__(self, reason_code: str, message: str) -> None:
        super().__init__(f"{reason_code}: {message}")
        self.reason_code = reason_code


@dataclass(frozen=True)
class CanonicalDemoOptions:
    bybit_demo: bool = False
    observe_only: bool = False
    once: bool = False
    set_version: str = STAGE_A_SET_VERSION


@dataclass(frozen=True)
class CanonicalDemoCycle:
    ran: bool
    skipped_reason: str | None = None
    stopped_reason: str | None = None
    report: Any = None


# Builder --------------------------------------------------------------------------------------


def build_canonical_demo_process(
    env: Mapping[str, str],
    options: CanonicalDemoOptions,
    *,
    transport: HttpTransport | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> CanonicalDemoProcess:
    """Run every start check and assemble the process. Raises CanonicalDemoRefused on refusal.

    `transport` replaces only the network transport behind the demo guard (tests).
    """

    runtime_env = dict(env)
    _refuse_unless_stage_a(runtime_env, options)
    config = _demo_config(runtime_env)
    try:
        credentials = load_bybit_credentials(runtime_env)
    except ConfigError:
        raise CanonicalDemoRefused("CREDENTIALS_MISSING", "BYBIT_API_KEY and BYBIT_API_SECRET are required") from None
    _LOGGER.info("demo credentials: present")
    dsn = str(runtime_env.get("TRIGGERTRADE_POSTGRES_DSN") or "").strip()
    if not dsn:
        raise CanonicalDemoRefused("POSTGRES_DSN_MISSING", "TRIGGERTRADE_POSTGRES_DSN is required")
    try:
        schema = canonical_schema_from_env(runtime_env)
    except ConfigError as exc:
        raise CanonicalDemoRefused("CANONICAL_SCHEMA_REFUSED", str(exc)) from None

    from triggertrade.persistence.message_store import MessageStore
    from triggertrade.persistence.trading_rules_store import TradingRulesStore
    from triggertrade.services import research_backtest_execution as research
    from triggertrade.services.bootstrap import runtime_db_path

    db_path = runtime_db_path(config, runtime_env)
    try:
        pinned = TradingRulesStore(db_path).get_current()
    except Exception as exc:  # noqa: BLE001 - unreadable rules refuse the start.
        _LOGGER.error("current trading rules cannot be read: %s", describe_failure(exc))
        pinned = None
    if pinned is None:
        raise CanonicalDemoRefused("RULES_UNAVAILABLE", "no current trading rules version in the settings")
    if pinned.draft.direction_mode is not DirectionMode.LONG_SHORT:
        raise CanonicalDemoRefused("RULES_NOT_LONG_SHORT", "the pinned trading rules must allow both directions")
    _LOGGER.info("pinned trading rules version: %s (%s)", pinned.rules_version_id, pinned.version)
    research_set = research._load_certified_research_sets().get(options.set_version)
    if research_set is None:
        raise CanonicalDemoRefused("SET_VERSION_UNKNOWN", f"Set version {options.set_version} is not certified")
    if options.set_version != STAGE_A_SET_VERSION:
        _LOGGER.warning(
            "Set version %s is used instead of the Stage A Set %s", options.set_version, STAGE_A_SET_VERSION
        )
    if any(item.symbol.strip().upper() == CONTEXT_SYMBOL for item in pinned.draft.coins):
        _LOGGER.warning("%s in the pinned coins is market context only and is not traded", CONTEXT_SYMBOL)
    coins = tuple(
        dict.fromkeys(
            item.symbol.strip().upper()
            for item in pinned.draft.coins
            if item.symbol.strip().upper() != CONTEXT_SYMBOL
        )
    )
    if not coins:
        raise CanonicalDemoRefused("NO_COINS", "the pinned trading rules hold no coin besides BTCUSDT")
    served = tuple(dict.fromkeys((*coins, CONTEXT_SYMBOL)))

    client = BybitDemoReadClient(
        credentials=credentials,
        linear_symbols={instrument_symbol_for_logical_symbol(symbol) for symbol in served},
        transport=transport,
    )
    reader = ReadOnlyBybitReader(client)
    access = read_key_access(reader)
    if access is None:
        raise CanonicalDemoRefused("KEY_NOT_ACCEPTED", "the venue did not confirm the demo API key")
    key_checked_at = clock()
    _LOGGER.info("key access: %s at %s", access, _text_time(key_checked_at))
    skew = measure_clock_skew(reader)
    if not skew.ok:
        raise CanonicalDemoRefused("CLOCK_SKEW", f"clock check against the venue failed: {skew.reason_code}")

    try:
        lock = claim_canonical_schema(dsn=dsn, schema=schema, migrate=apply_postgres_migrations)
    except ConfigError as exc:
        raise CanonicalDemoRefused("SCHEMA_NOT_OWNED", str(exc)) from None
    try:
        return _assemble(
            dsn=dsn,
            schema=schema,
            lock=lock,
            client=client,
            reader=reader,
            pinned=pinned,
            research_set=research_set,
            trigger_rules=research._load_certified_trigger_rules(),
            coins=coins,
            served=served,
            db_path=db_path,
            clock=clock,
            key_checked_at=key_checked_at,
            message_store=MessageStore(db_path),
            current_rules=TradingRulesStore(db_path, timeout=1.0).get_current,
        )
    except BaseException:
        lock.close()
        raise


def _refuse_unless_stage_a(env: Mapping[str, str], options: CanonicalDemoOptions) -> None:
    if not options.bybit_demo:
        raise CanonicalDemoRefused("BYBIT_DEMO_FLAG_MISSING", "--bybit-demo is required")
    if str(env.get(DEMO_ENABLE_ENV) or "").strip().lower() != DEMO_ENABLE_VALUE:
        raise CanonicalDemoRefused("DEMO_NOT_ENABLED", f"{DEMO_ENABLE_ENV}={DEMO_ENABLE_VALUE} is required")
    if not options.observe_only:
        raise CanonicalDemoRefused("OBSERVE_ONLY_REQUIRED", "Stage A runs only with --observe-only")
    mode = str(env.get("TRIGGERTRADE_TRADING_MODE") or "paper").strip().lower()
    live = str(env.get("TRIGGERTRADE_LIVE_TRADING_ENABLED") or "false").strip().lower()
    if mode != TradingMode.PAPER.value or live not in {"0", "false", "no", "off"}:
        raise CanonicalDemoRefused("LIVE_TRADING_CONFIGURED", "live trading must not be configured")


def _demo_config(env: dict[str, str]):
    from triggertrade.services.runtime import validate_bybit_demo_runtime_env

    try:
        config = load_config(env)
    except ConfigError as exc:
        raise CanonicalDemoRefused("CONFIG_REFUSED", str(exc)) from None
    if config.trading_mode is not TradingMode.PAPER or config.live_trading_enabled:
        raise CanonicalDemoRefused("LIVE_TRADING_CONFIGURED", "live trading must not be configured")
    try:
        validate_bybit_demo_runtime_env(env, config)
    except ConfigError as exc:
        raise CanonicalDemoRefused("DEMO_ENV_REFUSED", str(exc)) from None
    return config


def _assemble(
    *,
    dsn: str,
    schema: str,
    lock: CanonicalSchemaLock,
    client: BybitDemoReadClient,
    reader: ReadOnlyBybitReader,
    pinned,
    research_set,
    trigger_rules,
    coins: tuple[str, ...],
    served: tuple[str, ...],
    db_path,
    clock: Callable[[], datetime],
    key_checked_at: datetime,
    message_store,
    current_rules: Callable[[], Any],
) -> CanonicalDemoProcess:
    from triggertrade.services.canonical_chain import ChainConfiguration
    from triggertrade.services.canonical_loop import CanonicalLoop
    from triggertrade.services.canonical_settings import enabled_coins_from_rules, owner_messages
    from triggertrade.services.canonical_situation import SituationEvaluator, set_configuration_binding

    factory = PostgresConnectionFactory(dsn=dsn, schema=schema)
    facts = BybitVenueFactsCache(
        reader,
        symbols=served,
        venue_facts_builder=research_v1_venue_facts_builder(pinned),
        clock=clock,
        observe_only=not ENTRIES_ENABLED,
    )
    source = BybitLiveMarketSource(client=client, symbols=coins, instruments=facts.instrument, clock=clock)
    port = BybitCanonicalPort(reader=reader, facts=facts, symbols=served, clock=clock)
    enabled_coins = enabled_coins_from_rules(current_rules)
    _log_enabled_coins_outside_pinned(enabled_coins(), coins)
    configuration = ChainConfiguration(
        portfolio_id=PORTFOLIO_ID,
        rules=pinned,
        set_binding=set_configuration_binding(research_set),
        venue_facts=port.venue_facts,
        clock=clock,
        enabled_coins=enabled_coins,
        notify=owner_messages(message_store.create_message),
    )
    process = CanonicalDemoProcess(
        lock=lock,
        client=client,
        reader=reader,
        facts=facts,
        source=source,
        port=port,
        store=PostgresRuntimeStore(factory),
        clock=clock,
        key_checked_at=key_checked_at,
    )
    process.loop = CanonicalLoop(
        factory=factory,
        configuration=configuration,
        situations=SituationEvaluator(research_set=research_set, trigger_rules=trigger_rules, market=source),
        symbols=coins,
        port=port,
        account=port,
        heartbeats=process.heartbeats,
        conformance=None,
        read_pause=lambda: process.pause(READ_PAUSE_SECONDS),
        entries_enabled=ENTRIES_ENABLED,
    )
    _LOGGER.info(
        "canonical chain demo assembled: observe-only, schema owned, coins %s, context %s",
        ",".join(coins),
        CONTEXT_SYMBOL,
    )
    return process


def _log_enabled_coins_outside_pinned(enabled: frozenset[str] | None, pinned: tuple[str, ...]) -> None:
    """O2: coins the owner enabled in the current version that the pinned version lacks are ignored."""

    if enabled is None:
        _LOGGER.warning("enabled coins of the current rules cannot be read at start")
        return
    missing = sorted(enabled - set(pinned) - {CONTEXT_SYMBOL})
    if missing:
        _LOGGER.warning("enabled coins missing from the pinned rules (ignored): %s", ",".join(missing))
    else:
        _LOGGER.info("every enabled coin is in the pinned rules")


# Process --------------------------------------------------------------------------------------


class _CountingHeartbeats:
    """Adds transport, port and source counters to the loop heartbeat (no balances, ids or keys)."""

    def __init__(self, store: PostgresRuntimeStore, counters: Callable[[], dict[str, str]]) -> None:
        self._store = store
        self._counters = counters

    def record_heartbeat(self, heartbeat: RuntimeHeartbeat) -> RuntimeHeartbeat:
        try:
            extra = self._counters()
        except Exception as exc:  # noqa: BLE001 - counters never stop a heartbeat.
            _LOGGER.warning("heartbeat counters unavailable: %s", describe_failure(exc))
            extra = {}
        return self._store.record_heartbeat(replace(heartbeat, metadata={**(heartbeat.metadata or {}), **extra}))


class CanonicalDemoProcess:
    """One observe-only process; `run_once` is one cycle, `run_forever` runs until stopped."""

    def __init__(
        self,
        *,
        lock: CanonicalSchemaLock,
        client: BybitDemoReadClient,
        reader: ReadOnlyBybitReader,
        facts: BybitVenueFactsCache,
        source: BybitLiveMarketSource,
        port: BybitCanonicalPort,
        store: PostgresRuntimeStore,
        clock: Callable[[], datetime],
        key_checked_at: datetime,
    ) -> None:
        self.lock = lock
        self.client = client
        self.reader = reader
        self.facts = facts
        self.source = source
        self.port = port
        self.store = store
        self.heartbeats = _CountingHeartbeats(store, self.counters)
        self.loop: Any = None
        self._clock = clock
        self._key_checked_at = key_checked_at
        self._stop = threading.Event()
        self.stopped_reason: str | None = None

    @property
    def exit_code(self) -> int:
        return EXIT_OK if self.stopped_reason is None else EXIT_STOPPED

    def pause(self, seconds: float) -> None:
        self._stop.wait(seconds)

    def run_forever(self, stop: threading.Event, *, max_cycles: int | None = None) -> int:
        self._stop = stop
        cycles = 0
        try:
            while not stop.is_set():
                cycle = self.run_once()
                cycles += 1
                if cycle.stopped_reason is not None:
                    break
                if max_cycles is not None and cycles >= max_cycles:
                    break
                stop.wait(CYCLE_PAUSE_SECONDS)
        finally:
            self.close()
        return self.exit_code

    def run_once(self) -> CanonicalDemoCycle:
        if self.stopped_reason is not None:
            return CanonicalDemoCycle(ran=False, stopped_reason=self.stopped_reason)
        if not self.lock.held():
            return self._halt("SCHEMA_LOCK_LOST")
        skew = measure_clock_skew(self.reader)
        if not skew.ok:
            _LOGGER.warning("cycle skipped: clock check failed: %s", skew.reason_code)
            self._launcher_heartbeat("DEGRADED", f"cycle_skipped:{skew.reason_code}")
            return CanonicalDemoCycle(ran=False, skipped_reason=skew.reason_code)
        now = self._clock()
        if now - self._key_checked_at >= KEY_RECHECK:
            access = read_key_access(self.reader)
            if access is None:
                return self._halt("KEY_NOT_ACCEPTED")
            self._key_checked_at = now
            _LOGGER.info("key access: %s at %s", access, _text_time(now))
        for name, step in (("venue facts refresh", self.facts.refresh), ("market poll", self.source.poll)):
            try:
                step()
            except Exception as exc:  # noqa: BLE001 - missing facts, never a stopped process.
                _LOGGER.warning("%s failed: %s", name, describe_failure(exc))
        try:
            report = self.loop.run_once()
        except Exception as exc:  # noqa: BLE001 - the loop guards its steps; anything else stops the process.
            _LOGGER.error("loop cycle failed: %s", describe_failure(exc))
            return self._halt("LOOP_FAILURE")
        if report.blocked_reason is not None:
            self._launcher_heartbeat("BLOCKED", "loop_blocked")
        else:
            self._launcher_heartbeat("RUNNING", "observe_only")
        return CanonicalDemoCycle(ran=True, report=report)

    def close(self) -> None:
        self.lock.close()

    def counters(self) -> dict[str, str]:
        transport = self.client.transport.counters()
        values = {
            "mode": "observe_only",
            "transport_get_calls": str(transport.get_calls),
            "transport_post_calls": str(transport.post_calls),
            "transport_other_method_calls": str(transport.other_method_calls),
            "transport_refused": str(transport.refused),
            "transport_throttled": str(transport.throttled),
            "transport_failed": str(transport.failed),
            "port_submit_refusals": str(self.port.submit_refusals),
            "port_cancel_noops": str(self.port.cancel_noops),
            "margin_mode": self.facts.margin_mode,
            "position_modes": ",".join(f"{name}={count}" for name, count in sorted(self.facts.position_modes().items())),
            "venue_facts_refresh_failures": str(self.facts.refresh_failures),
        }
        totals: Counter[str] = Counter()
        per_symbol: list[str] = []
        for symbol, items in sorted(self.source.counters().items()):
            totals.update(items)
            notable = {
                name: count
                for name, count in items.items()
                if name
                in {
                    "cutoffs_missing",
                    "tape_gaps",
                    "tape_windows_incomplete",
                    "candle_gaps",
                    "candle_failures",
                    "tape_failures",
                }
                and count
            }
            if notable:
                per_symbol.append(symbol + ":" + ",".join(f"{name}={count}" for name, count in sorted(notable.items())))
        for name, count in sorted(totals.items()):
            values[f"source_{name}"] = str(count)
        values["source_symbols_attention"] = ";".join(per_symbol)
        reader = getattr(self.loop, "given_up_cutoffs", None)
        given_up = reader() if callable(reader) else {}
        values["cutoffs_given_up"] = str(sum(given_up.values()))
        values["cutoffs_given_up_by_symbol"] = ";".join(
            f"{symbol}={count}" for symbol, count in sorted(given_up.items()) if count
        )
        return values

    def _halt(self, reason: str) -> CanonicalDemoCycle:
        self.stopped_reason = reason
        _LOGGER.error("canonical chain demo stops: %s", reason)
        self._launcher_heartbeat("BLOCKED", f"stopped:{reason}")
        self._stop.set()
        self.lock.close()
        return CanonicalDemoCycle(ran=False, stopped_reason=reason)

    def _launcher_heartbeat(self, status: str, detail: str) -> None:
        try:
            self.store.record_heartbeat(
                RuntimeHeartbeat(
                    component=LAUNCHER_COMPONENT,
                    status=status,
                    observed_at=_text_time(self._clock()),
                    detail=detail,
                    metadata=self.counters(),
                )
            )
        except Exception as exc:  # noqa: BLE001 - a lost status record never stops the process.
            _LOGGER.warning("launcher heartbeat was not stored: %s", describe_failure(exc))


def _text_time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


# Command line ---------------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m triggertrade.services.canonical_demo_runtime",
        description="Canonical chain on Bybit Demo, Stage A (observe-only).",
    )
    parser.add_argument("--bybit-demo", action="store_true", help="required: run against the Bybit Demo account")
    parser.add_argument("--observe-only", action="store_true", help="required in Stage A: no order leaves the process")
    parser.add_argument("--once", action="store_true", help="run one cycle and exit")
    parser.add_argument("--set-version", default=STAGE_A_SET_VERSION, help=argparse.SUPPRESS)
    return parser


def main(argv: list[str] | None = None, *, env: Mapping[str, str] | None = None) -> int:
    from triggertrade.services.bootstrap import merged_runtime_env

    arguments = _parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    options = CanonicalDemoOptions(
        bybit_demo=arguments.bybit_demo,
        observe_only=arguments.observe_only,
        once=arguments.once,
        set_version=arguments.set_version,
    )
    runtime_env = merged_runtime_env() if env is None else dict(env)
    try:
        process = build_canonical_demo_process(runtime_env, options)
    except CanonicalDemoRefused as exc:
        _LOGGER.error("canonical chain demo refused to start: %s", exc)
        return EXIT_REFUSED
    except Exception as exc:  # noqa: BLE001 - type and place only, never the message.
        _LOGGER.error("canonical chain demo failed to start: %s", describe_failure(exc))
        return EXIT_REFUSED
    stop = threading.Event()
    _install_stop_handlers(stop)
    try:
        return process.run_forever(stop, max_cycles=1 if options.once else None)
    except Exception as exc:  # noqa: BLE001 - type and place only, never the message or a traceback.
        _LOGGER.error("canonical chain demo stopped: %s", describe_failure(exc))
        return EXIT_STOPPED


def _install_stop_handlers(stop: threading.Event) -> None:
    def handle(signum, frame):  # noqa: ANN001 - stdlib signal handler signature.
        stop.set()

    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(signum, handle)
        except (ValueError, OSError):
            continue


__all__ = [
    "CanonicalDemoCycle",
    "CanonicalDemoOptions",
    "CanonicalDemoProcess",
    "CanonicalDemoRefused",
    "DEMO_ENABLE_ENV",
    "STAGE_A_SET_VERSION",
    "build_canonical_demo_process",
    "main",
]


if __name__ == "__main__":
    raise SystemExit(main())
