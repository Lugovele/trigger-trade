"""Continuous paper trading runtime for the proven TriggerTrade slice."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
import time
from typing import Callable

from triggertrade.config import (
    AppConfig,
    BybitEnvironment,
    ConfigError,
    ExecutionVenue,
    Market,
    TradingMode,
    load_config,
    load_bybit_credentials,
)
from triggertrade.exchanges import BybitApiError, BybitDemoClient
from triggertrade.market_data import BybitCandle, BybitInstrument, MarketObservation, parse_spot_candles, parse_spot_instrument
from triggertrade.persistence import (
    CandleLifecycle,
    ExecutionStore,
    RuntimeCheckpoint,
    RuntimeStore,
    TraceStore,
)
from triggertrade.services.bootstrap import ensure_runtime_registry_initialized, merged_runtime_env, runtime_db_path
from triggertrade.services.runtime_storage import canonical_runtime_state_store_from_env


class RuntimeStatus(StrEnum):
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"
    ERROR = "error"


CANONICAL_RUNTIME_KIND = "target_message_worker"
LEGACY_DEMO_FUTURES_RUNTIME_KIND = "legacy_demo_futures_dual_lane"
LEGACY_DEMO_FUTURES_RUNTIME_OPT_IN = "TRIGGERTRADE_ALLOW_LEGACY_DEMO_FUTURES_RUNTIME"


@dataclass(frozen=True)
class RuntimeCycleResult:
    candle_id: str | None
    signal_type: str | None
    intent_id: str | None = None
    risk_decision_id: str | None = None
    risk_approved: bool | None = None
    execution_status: str | None = None
    skipped_reason: str | None = None


@dataclass(frozen=True)
class CompletedCandle:
    symbol: str
    timeframe: str
    candle_id: str
    open_time: datetime
    close_time: datetime
    candle: BybitCandle
    previous_candle: BybitCandle


class PaperTradingRuntime:
    def __init__(
        self,
        *,
        config: AppConfig,
        market_client: BybitDemoClient,
        execution_store: ExecutionStore,
        trace_store: TraceStore,
        runtime_store: RuntimeStore,
        paper_adapter: PaperExecutionAdapter | None = None,
        clock: Callable[[], datetime] | None = None,
        sleeper: Callable[[int], None] | None = None,
        logger: Callable[[str], None] | None = None,
    ) -> None:
        if paper_adapter is None:
            from triggertrade.execution import PaperExecutionAdapter

            paper_adapter = PaperExecutionAdapter(clock_ms=lambda: int(time.time() * 1000))
        self._config = config
        self._market_client = market_client
        self._execution_store = execution_store
        self._trace_store = trace_store
        self._runtime_store = runtime_store
        self._paper_adapter = paper_adapter
        self._clock = clock or (lambda: datetime.now(UTC))
        self._sleeper = sleeper or time.sleep
        self._logger = logger or (lambda message: print(message))
        self.status = RuntimeStatus.STOPPED
        self._stop_requested = False

    def process_once(self) -> RuntimeCycleResult:
        from triggertrade.risk import RiskManager
        from triggertrade.strategies import BuyCandidateStrategy
        from triggertrade.triggers import PercentagePriceMoveTrigger, SignalType

        self._validate_safe_config()
        try:
            instrument = parse_spot_instrument(
                self._market_client.instrument_metadata(self._config.paper_runtime.symbol).result
            )
            candles = parse_spot_candles(
                self._market_client.recent_candles(
                    self._config.paper_runtime.symbol,
                    interval=_bybit_interval(self._config.paper_runtime.candle_interval),
                    limit=4,
                ).result
            )
            checkpoint = self._runtime_store.get_checkpoint(
                self._config.paper_runtime.symbol,
                self._config.paper_runtime.candle_interval,
            )
            completed = next_completed_candle(
                candles,
                symbol=self._config.paper_runtime.symbol,
                timeframe=self._config.paper_runtime.candle_interval,
                now=self._clock(),
                checkpoint=checkpoint,
            )
        except RuntimeGapError as exc:
            self._log(f"runtime checkpoint gap: {exc.__class__.__name__}")
            return RuntimeCycleResult(None, None, skipped_reason="checkpoint_gap")
        except (BybitApiError, ValueError) as exc:
            self._log(f"market data unavailable: {exc.__class__.__name__}")
            return RuntimeCycleResult(None, None, skipped_reason="market_data_unavailable")

        if completed is None:
            latest = latest_completed_candle(
                candles,
                symbol=self._config.paper_runtime.symbol,
                timeframe=self._config.paper_runtime.candle_interval,
                now=self._clock(),
            )
            if latest is not None and self._is_checkpointed(latest):
                return RuntimeCycleResult(latest.candle_id, None, skipped_reason="already_processed")
            return RuntimeCycleResult(None, None, skipped_reason="no_completed_candle")

        existing = self._runtime_store.get_lifecycle(completed.candle_id)
        if existing is not None and existing.status in {"no_signal", "no_intent", "risk_rejected", "completed"}:
            self._checkpoint(completed)
            return RuntimeCycleResult(completed.candle_id, None, skipped_reason="already_durable")

        observation = observation_from_completed_candle(
            completed,
            source="bybit_demo_public_candles",
            stale_after_seconds=self._config.risk_rules.stale_after_seconds,
        )
        trigger = PercentagePriceMoveTrigger(self._config.trigger_rule, symbol=self._config.paper_runtime.symbol)
        signal = trigger.evaluate(observation, now=self._clock())
        self._trace_store.save_trigger_evaluation(signal)
        self._runtime_store.save_lifecycle(
            CandleLifecycle(
                candle_id=completed.candle_id,
                symbol=completed.symbol,
                timeframe=completed.timeframe,
                candle_open_time=completed.open_time.isoformat(),
                status="trigger_evaluated",
                signal_id=signal.signal_id,
            )
        )

        if signal.signal_type is SignalType.NO_SIGNAL:
            self._runtime_store.save_lifecycle(
                CandleLifecycle(
                    candle_id=completed.candle_id,
                    symbol=completed.symbol,
                    timeframe=completed.timeframe,
                    candle_open_time=completed.open_time.isoformat(),
                    status="no_signal",
                    signal_id=signal.signal_id,
                    processed_at=self._clock().isoformat(),
                )
            )
            self._checkpoint(completed)
            return RuntimeCycleResult(completed.candle_id, signal.signal_type.value)

        strategy = BuyCandidateStrategy(self._config.strategy_rule, self._config.risk_rules)
        intent = strategy.decide(signal=signal, observation=observation, instrument=instrument)
        if intent is None:
            self._runtime_store.save_lifecycle(
                CandleLifecycle(
                    candle_id=completed.candle_id,
                    symbol=completed.symbol,
                    timeframe=completed.timeframe,
                    candle_open_time=completed.open_time.isoformat(),
                    status="no_intent",
                    signal_id=signal.signal_id,
                    processed_at=self._clock().isoformat(),
                )
            )
            self._checkpoint(completed)
            return RuntimeCycleResult(completed.candle_id, signal.signal_type.value, skipped_reason="no_intent")

        self._trace_store.save_strategy_decision(intent)
        existing_execution = self._execution_store.get_by_intent(intent.intent_id)
        if existing_execution is not None:
            from triggertrade.execution import ExecutionService

            service = ExecutionService(
                config=self._config,
                adapter=self._paper_adapter,
                store=self._execution_store,
                instrument=instrument,
                available_quote_balance=self._config.paper_runtime.paper_quote_balance,
            )
            record = service.reconcile(existing_execution)
            if record.status.value == "unknown":
                self._runtime_store.save_lifecycle(
                    CandleLifecycle(
                        candle_id=completed.candle_id,
                        symbol=completed.symbol,
                        timeframe=completed.timeframe,
                        candle_open_time=completed.open_time.isoformat(),
                        status="execution_unknown",
                        signal_id=signal.signal_id,
                        intent_id=intent.intent_id,
                        execution_intent_id=record.intent_id,
                        error="execution_reconciliation_unknown",
                    )
                )
                return RuntimeCycleResult(
                    completed.candle_id,
                    signal.signal_type.value,
                    intent.intent_id,
                    execution_status=record.status.value,
                    skipped_reason="execution_unknown",
                )
            self._runtime_store.save_lifecycle(
                CandleLifecycle(
                    candle_id=completed.candle_id,
                    symbol=completed.symbol,
                    timeframe=completed.timeframe,
                    candle_open_time=completed.open_time.isoformat(),
                    status="completed",
                    signal_id=signal.signal_id,
                    intent_id=intent.intent_id,
                    risk_decision_id=existing_execution.risk_decision_id,
                    execution_intent_id=record.intent_id,
                    processed_at=self._clock().isoformat(),
                )
            )
            self._checkpoint(completed)
            return RuntimeCycleResult(
                completed.candle_id,
                signal.signal_type.value,
                intent.intent_id,
                existing_execution.risk_decision_id,
                True,
                record.status.value,
            )

        risk = RiskManager(
            config=self._config,
            risk_config=self._config.risk_rules,
            execution_store=self._execution_store,
        ).evaluate(
            intent=intent,
            observation=observation,
            available_quote_balance=self._config.paper_runtime.paper_quote_balance,
            now=self._clock(),
        )
        self._trace_store.save_risk_decision(risk)
        self._runtime_store.save_lifecycle(
            CandleLifecycle(
                candle_id=completed.candle_id,
                symbol=completed.symbol,
                timeframe=completed.timeframe,
                candle_open_time=completed.open_time.isoformat(),
                status="risk_recorded",
                signal_id=signal.signal_id,
                intent_id=intent.intent_id,
                risk_decision_id=risk.risk_decision_id,
            )
        )

        if not risk.approved:
            self._runtime_store.save_lifecycle(
                CandleLifecycle(
                    candle_id=completed.candle_id,
                    symbol=completed.symbol,
                    timeframe=completed.timeframe,
                    candle_open_time=completed.open_time.isoformat(),
                    status="risk_rejected",
                    signal_id=signal.signal_id,
                    intent_id=intent.intent_id,
                    risk_decision_id=risk.risk_decision_id,
                    processed_at=self._clock().isoformat(),
                )
            )
            self._checkpoint(completed)
            return RuntimeCycleResult(completed.candle_id, signal.signal_type.value, intent.intent_id, risk.risk_decision_id, False)

        from triggertrade.execution import ExecutionError, ExecutionService

        service = ExecutionService(
            config=self._config,
            adapter=self._paper_adapter,
            store=self._execution_store,
            instrument=instrument,
            available_quote_balance=self._config.paper_runtime.paper_quote_balance,
        )
        try:
            record = service.submit_approved_limit_order(intent=intent, risk_decision=risk)
            record = service.reconcile(record)
        except ExecutionError as exc:
            self._runtime_store.save_lifecycle(
                CandleLifecycle(
                    candle_id=completed.candle_id,
                    symbol=completed.symbol,
                    timeframe=completed.timeframe,
                    candle_open_time=completed.open_time.isoformat(),
                    status="execution_error",
                    signal_id=signal.signal_id,
                    intent_id=intent.intent_id,
                    risk_decision_id=risk.risk_decision_id,
                    error=exc.__class__.__name__,
                )
            )
            return RuntimeCycleResult(completed.candle_id, signal.signal_type.value, intent.intent_id, risk.risk_decision_id, True, skipped_reason="execution_error")
        if record.status.value == "unknown":
            self._runtime_store.save_lifecycle(
                CandleLifecycle(
                    candle_id=completed.candle_id,
                    symbol=completed.symbol,
                    timeframe=completed.timeframe,
                    candle_open_time=completed.open_time.isoformat(),
                    status="execution_unknown",
                    signal_id=signal.signal_id,
                    intent_id=intent.intent_id,
                    risk_decision_id=risk.risk_decision_id,
                    execution_intent_id=record.intent_id,
                    error="execution_reconciliation_unknown",
                )
            )
            return RuntimeCycleResult(
                completed.candle_id,
                signal.signal_type.value,
                intent.intent_id,
                risk.risk_decision_id,
                True,
                record.status.value,
                skipped_reason="execution_unknown",
            )

        self._runtime_store.save_lifecycle(
            CandleLifecycle(
                candle_id=completed.candle_id,
                symbol=completed.symbol,
                timeframe=completed.timeframe,
                candle_open_time=completed.open_time.isoformat(),
                status="completed",
                signal_id=signal.signal_id,
                intent_id=intent.intent_id,
                risk_decision_id=risk.risk_decision_id,
                execution_intent_id=record.intent_id,
                processed_at=self._clock().isoformat(),
            )
        )
        self._checkpoint(completed)
        return RuntimeCycleResult(
            completed.candle_id,
            signal.signal_type.value,
            intent.intent_id,
            risk.risk_decision_id,
            True,
            record.status.value,
        )

    def run_forever(self, max_cycles: int | None = None) -> None:
        self._validate_safe_config()
        self.status = RuntimeStatus.STARTING
        cycles = 0
        try:
            self.status = RuntimeStatus.RUNNING
            while not self._stop_requested:
                self.process_once()
                cycles += 1
                if max_cycles is not None and cycles >= max_cycles:
                    break
                self._sleeper(self._config.paper_runtime.poll_interval_seconds)
        except KeyboardInterrupt:
            self._log("shutdown requested")
        except Exception as exc:
            self.status = RuntimeStatus.ERROR
            self._log(f"runtime error: {exc.__class__.__name__}")
            return
        finally:
            if self.status is not RuntimeStatus.ERROR:
                self.status = RuntimeStatus.STOPPED

    def stop(self) -> None:
        self._stop_requested = True
        self.status = RuntimeStatus.STOPPING

    def _validate_safe_config(self) -> None:
        if self._config.trading_mode is not TradingMode.PAPER:
            raise ConfigError("paper runtime requires paper trading mode")
        if self._config.live_trading_enabled:
            raise ConfigError("paper runtime requires live trading disabled")
        if self._config.execution_venue is not ExecutionVenue.LOCAL_PAPER:
            raise ConfigError("continuous paper runtime requires local_paper execution venue")
        if self._config.bybit.environment is not BybitEnvironment.DEMO:
            raise ConfigError("paper runtime requires Bybit Demo public market data")
        if self._config.bybit.base_url != "https://api-demo.bybit.com":
            raise ConfigError("paper runtime requires the Bybit Demo base URL")
        if self._config.market is not Market.SPOT:
            raise ConfigError("paper runtime supports only spot market data")
        if self._config.paper_runtime.symbol != "BTCUSDT":
            raise ConfigError("paper runtime supports only BTCUSDT")
        if _bybit_interval(self._config.paper_runtime.candle_interval) != "1":
            raise ConfigError("paper runtime currently supports only the 1 minute BTCUSDT candle interval")

    def _is_checkpointed(self, candle: CompletedCandle) -> bool:
        checkpoint = self._runtime_store.get_checkpoint(candle.symbol, candle.timeframe)
        return checkpoint is not None and checkpoint.last_processed_candle_id == candle.candle_id

    def _checkpoint(self, candle: CompletedCandle) -> None:
        self._runtime_store.checkpoint(
            RuntimeCheckpoint(
                symbol=candle.symbol,
                timeframe=candle.timeframe,
                last_processed_candle_id=candle.candle_id,
                last_processed_candle_open_time=candle.open_time.isoformat(),
                last_processed_at=self._clock().isoformat(),
                runtime_version=self._config.paper_runtime.version,
            )
        )

    def _log(self, message: str) -> None:
        self._logger(f"triggertrade paper runtime: {message}")


def latest_completed_candle(
    candles: tuple[BybitCandle, ...],
    *,
    symbol: str,
    timeframe: str,
    now: datetime,
) -> CompletedCandle | None:
    interval = interval_delta(timeframe)
    sorted_candles = sorted(candles, key=lambda candle: candle.start_time_ms)
    completed = [
        candle
        for candle in sorted_candles
        if _open_time(candle).replace(tzinfo=UTC) + interval <= now
    ]
    if len(completed) < 2:
        return None
    latest = completed[-1]
    previous = completed[-2]
    return _completed_candle(symbol, timeframe, interval, latest, previous)


def next_completed_candle(
    candles: tuple[BybitCandle, ...],
    *,
    symbol: str,
    timeframe: str,
    now: datetime,
    checkpoint: RuntimeCheckpoint | None,
) -> CompletedCandle | None:
    interval = interval_delta(timeframe)
    sorted_candles = sorted(candles, key=lambda candle: candle.start_time_ms)
    completed = [
        candle
        for candle in sorted_candles
        if _open_time(candle).replace(tzinfo=UTC) + interval <= now
    ]
    if len(completed) < 2:
        return None
    candidates = [
        _completed_candle(symbol, timeframe, interval, completed[index], completed[index - 1])
        for index in range(1, len(completed))
    ]
    if checkpoint is None:
        return candidates[-1]
    last_open = datetime.fromisoformat(checkpoint.last_processed_candle_open_time)
    for candidate in candidates:
        if candidate.open_time > last_open:
            if candidate.open_time != last_open + interval:
                raise RuntimeGapError("first new completed candle is outside the checkpoint continuity window")
            return candidate
    return None


def _completed_candle(
    symbol: str,
    timeframe: str,
    interval: timedelta,
    latest: BybitCandle,
    previous: BybitCandle,
) -> CompletedCandle:
    open_time = _open_time(latest)
    return CompletedCandle(
        symbol=symbol,
        timeframe=timeframe,
        candle_id=candle_id(symbol, timeframe, open_time),
        open_time=open_time,
        close_time=open_time + interval,
        candle=latest,
        previous_candle=previous,
    )


def observation_from_completed_candle(
    candle: CompletedCandle,
    *,
    source: str,
    stale_after_seconds: int,
) -> MarketObservation:
    return MarketObservation(
        symbol=candle.symbol,
        observed_at=candle.close_time,
        current_price=candle.candle.close,
        previous_price=candle.previous_candle.close,
        window=_window_label(candle.timeframe),
        source=source,
        stale_after_seconds=stale_after_seconds,
    )


def candle_id(symbol: str, timeframe: str, open_time: datetime) -> str:
    return f"{symbol.upper()}:{_window_label(timeframe)}:{open_time.astimezone(UTC).isoformat()}"


def interval_delta(timeframe: str) -> timedelta:
    normalized = _window_label(timeframe)
    if normalized != "1m":
        raise ValueError("only 1m candle interval is supported")
    return timedelta(minutes=1)


def _bybit_interval(timeframe: str) -> str:
    if timeframe.strip().lower() in {"1", "1m"}:
        return "1"
    raise ValueError("only 1m candle interval is supported")


def _window_label(timeframe: str) -> str:
    if timeframe.strip().lower() in {"1", "1m"}:
        return "1m"
    raise ValueError("only 1m candle interval is supported")


def _open_time(candle: BybitCandle) -> datetime:
    return datetime.fromtimestamp(candle.start_time_ms / 1000, UTC)


class RuntimeGapError(RuntimeError):
    pass


def validate_canonical_runtime_config(config: AppConfig) -> None:
    if config.execution_venue is ExecutionVenue.LOCAL_PAPER:
        raise ConfigError("canonical runtime cannot select legacy LOCAL_PAPER execution")
    if config.execution_venue is ExecutionVenue.BYBIT_DEMO:
        raise ConfigError("canonical runtime cannot select legacy spot Bybit execution")
    if config.execution_venue is not ExecutionVenue.BYBIT_DEMO_FUTURES:
        raise ConfigError("canonical runtime requires bybit_demo_futures execution venue")
    if config.market is not Market.LINEAR or config.futures_runtime.category != "linear":
        raise ConfigError("canonical runtime requires linear futures market configuration")
    if config.futures_runtime.active_execution_venue is not ExecutionVenue.BYBIT_DEMO_FUTURES:
        raise ConfigError("canonical runtime ACTIVE lane requires Bybit Demo futures execution")
    if config.futures_runtime.test_execution_venue is not ExecutionVenue.LOCAL_TEST_SIMULATION:
        raise ConfigError("canonical runtime TEST lane requires local test simulation")


def validate_bybit_demo_runtime_env(env: dict[str, str], config: AppConfig) -> None:
    """Fail closed unless Demo execution can only target Bybit Demo linear."""

    required_values = {
        "TRIGGERTRADE_BYBIT_ENV": "demo",
        "BYBIT_BASE_URL": "https://api-demo.bybit.com",
        "TRIGGERTRADE_MARKET": "linear",
        "TRIGGERTRADE_CATEGORY": "linear",
    }
    for name, expected in required_values.items():
        actual = str(env.get(name) or "").strip().lower()
        if actual != expected:
            raise ConfigError(f"{name} must be explicitly set to {expected} for Bybit Demo execution")
    if config.bybit.environment is not BybitEnvironment.DEMO:
        raise ConfigError("Bybit Demo execution requires TRIGGERTRADE_BYBIT_ENV=demo")
    if config.bybit.base_url != "https://api-demo.bybit.com":
        raise ConfigError("Bybit Demo execution requires BYBIT_BASE_URL=https://api-demo.bybit.com")
    if config.market is not Market.LINEAR or config.futures_runtime.category != "linear":
        raise ConfigError("Bybit Demo execution requires linear market/category configuration")


def validate_bybit_demo_private_runtime_env(env: dict[str, str], config: AppConfig) -> None:
    """Fail closed unless private Demo execution has endpoint safety and credentials."""

    validate_bybit_demo_runtime_env(env, config)
    load_bybit_credentials(env)


def runtime_state_store_from_env(env: dict[str, str], db_path):
    if env.get("TRIGGERTRADE_POSTGRES_DSN"):
        return canonical_runtime_state_store_from_env(env, component="runtime state store")
    return RuntimeStore(db_path)


def build_canonical_runtime_from_env(env: dict[str, str]):
    from triggertrade.persistence import PostgresConnectionFactory, PostgresSettings, apply_postgres_migrations
    from triggertrade.persistence.postgres_runtime_store import PostgresRuntimeStore
    from triggertrade.persistence.postgres_futures_stores import (
        PostgresFuturesAccountingStore,
        PostgresFuturesExecutionStore,
        PostgresFuturesPositionStore,
        PostgresOperatorStateStore,
    )
    from triggertrade.backtest.data import BybitHistoricalDataSource
    from triggertrade.execution.bybit_futures import BybitFuturesExecutionAdapter
    from triggertrade.services.futures_runtime import FuturesOperatorExecutionRuntime
    from triggertrade.services.research_backtest_execution import CanonicalResearchBacktestExecutionExecutor
    from triggertrade.services.research_demo_execution import (
        CanonicalResearchDemoExecutionExecutor,
        CanonicalResearchDemoTradingCycleProvider,
    )
    from triggertrade.services.canonical_schema_ownership import (
        OrdinaryWorkerConnectionFactory,
        refuse_canonical_schema,
    )
    from triggertrade.services.runtime_storage import require_canonical_durable_runtime_state
    from triggertrade.services.trading_worker import build_target_trading_worker

    runtime_env = dict(env)
    require_canonical_durable_runtime_state(runtime_env, component="trading worker")
    config = load_config(runtime_env)
    validate_canonical_runtime_config(config)
    validate_bybit_demo_private_runtime_env(runtime_env, config)
    settings = PostgresSettings.from_env(runtime_env)
    # A schema owned by the canonical chain demo is refused before anything touches it.
    refuse_canonical_schema(dsn=settings.dsn, schema=settings.schema)
    apply_postgres_migrations(dsn=settings.dsn, schema=settings.schema)
    factory = PostgresConnectionFactory(dsn=settings.dsn, schema=settings.schema)
    credentials = load_bybit_credentials(runtime_env)
    market_client = BybitDemoClient(config=config.bybit, credentials=credentials)
    db_path = runtime_db_path(config, runtime_env)
    futures_execution_store = PostgresFuturesExecutionStore(factory)
    accounting_store = PostgresFuturesAccountingStore(factory)
    position_store = PostgresFuturesPositionStore(factory)
    operator_state_store = PostgresOperatorStateStore(factory)
    operator_executor = FuturesOperatorExecutionRuntime(
        config=config,
        market_client=market_client,
        futures_execution_store=futures_execution_store,
        accounting_store=accounting_store,
        position_store=position_store,
        operator_state_store=operator_state_store,
        instrument_catalog=_BybitRuntimeInstrumentCatalog(market_client),
        active_adapter=BybitFuturesExecutionAdapter(market_client),
    )
    research_demo_executor = None
    if _env_true(runtime_env.get("TRIGGERTRADE_RESEARCH_DEMO_HANDOFF_ENABLED")):
        instrument_catalog = _BybitRuntimeInstrumentCatalog(market_client)
        active_adapter = BybitFuturesExecutionAdapter(market_client)
        research_demo_executor = CanonicalResearchDemoExecutionExecutor(
            config=config,
            factory=factory,
            trading_cycle=CanonicalResearchDemoTradingCycleProvider(
                config=config,
                factory=factory,
                market_client=market_client,
                futures_execution_store=futures_execution_store,
                accounting_store=accounting_store,
                runtime_store=PostgresRuntimeStore(factory),
                operator_state_store=operator_state_store,
                position_store=position_store,
                instrument_catalog=instrument_catalog,
                active_adapter=active_adapter,
                allow_uncertified_active_formula_execution=True,
            ),
            accounting_store=accounting_store,
        )
    research_backtest_executor = CanonicalResearchBacktestExecutionExecutor(
        config=config,
        db_path=db_path,
        factory=factory,
        historical_source=BybitHistoricalDataSource(market_client),
        instrument_provider=lambda symbol: _research_backtest_instrument(market_client, symbol),
    )
    return build_target_trading_worker(
        # Every message-client connection rechecks the owner marker, so the first claim of each
        # worker cycle stops the worker once the canonical chain owns this schema.
        factory=OrdinaryWorkerConnectionFactory(dsn=settings.dsn, schema=settings.schema),
        runtime_store=PostgresRuntimeStore(factory),
        operator_executor=operator_executor,
        research_backtest_executor=research_backtest_executor,
        research_demo_executor=research_demo_executor,
        worker_id=str(runtime_env.get("TRIGGERTRADE_WORKER_ID") or "").strip() or None,
        poll_seconds=_poll_seconds(runtime_env, key="TRIGGERTRADE_WORKER_POLL_SECONDS", default="5"),
    )


def _research_backtest_instrument(market_client, symbol: str):
    from triggertrade.instruments import catalog_hash, instrument_from_bybit
    from triggertrade.instruments.catalog import CatalogError, with_catalog_hash

    expected = symbol.strip().upper()
    response = market_client.linear_instrument_metadata(expected)
    updated_at = _bybit_response_time_iso(response)
    for candidate in response.result.get("list") or ():
        if str(candidate.get("symbol") or "").upper() == expected:
            item = candidate
            break
    else:
        raise CatalogError(f"Bybit response did not include expected symbol {expected}")
    instrument = instrument_from_bybit(item, updated_at=updated_at)
    return with_catalog_hash(instrument, catalog_hash((instrument,)))


def _bybit_response_time_iso(response) -> str:
    from triggertrade.instruments.catalog import CatalogError

    raw_time = getattr(response, "time", None)
    if raw_time in {None, ""}:
        raise CatalogError("instrument metadata source timestamp unavailable")
    try:
        millis = int(str(raw_time))
    except ValueError as exc:
        raise CatalogError("instrument metadata source timestamp invalid") from exc
    return datetime.fromtimestamp(millis / 1000, UTC).isoformat()


def build_legacy_demo_futures_runtime_from_env(env: dict[str, str]):
    from triggertrade.config import load_bybit_credentials
    from triggertrade.persistence import (
        FuturesExecutionStore,
        OperatorStateStore,
        TriggerSetStore,
    )
    from triggertrade.persistence.futures_accounting_store import FuturesAccountingStore
    from triggertrade.services.futures_runtime import (
        UNCERTIFIED_DEMO_ACTIVE_FORMULA_EXECUTION_OPT_IN,
        FuturesDualLaneRuntime,
    )

    runtime_env = dict(env)
    if not _env_true(runtime_env.get(LEGACY_DEMO_FUTURES_RUNTIME_OPT_IN)):
        raise ConfigError(f"legacy demo futures runtime requires explicit {LEGACY_DEMO_FUTURES_RUNTIME_OPT_IN}=1")
    config = load_config(runtime_env)
    validate_canonical_runtime_config(config)
    validate_bybit_demo_private_runtime_env(runtime_env, config)
    db_path = runtime_db_path(config, runtime_env)
    if str(runtime_env.get("TRIGGERTRADE_POSTGRES_DSN") or "").strip():
        from triggertrade.persistence import PostgresSettings
        from triggertrade.services.canonical_schema_ownership import refuse_canonical_schema

        settings = PostgresSettings.from_env(runtime_env)
        refuse_canonical_schema(dsn=settings.dsn, schema=settings.schema)
    ensure_runtime_registry_initialized(db_path)
    runtime_store = runtime_state_store_from_env(runtime_env, db_path)
    credentials = load_bybit_credentials(runtime_env)
    market_client = BybitDemoClient(config=config.bybit, credentials=credentials)
    return FuturesDualLaneRuntime(
        config=config,
        market_client=market_client,
        futures_execution_store=FuturesExecutionStore(db_path),
        accounting_store=FuturesAccountingStore(db_path),
        trace_store=TraceStore(db_path),
        runtime_store=runtime_store,
        trigger_set_store=TriggerSetStore(db_path),
        operator_state_store=OperatorStateStore(db_path),
        allow_uncertified_active_formula_execution=_env_true(
            runtime_env.get(UNCERTIFIED_DEMO_ACTIVE_FORMULA_EXECUTION_OPT_IN)
        ),
    )


build_runtime_from_env = build_canonical_runtime_from_env


def _env_true(value: object) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _poll_seconds(env: dict[str, str], *, key: str, default: str) -> float:
    raw = str(env.get(key) or default).strip()
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{key} must be numeric") from exc
    if value <= 0:
        raise ConfigError(f"{key} must be positive")
    return min(value, 300.0)


class _BybitRuntimeInstrumentCatalog:
    """Runtime-only Bybit instrument resolver without a SQLite cache dependency."""

    def __init__(self, client: BybitDemoClient) -> None:
        self._client = client
        self._cache: dict[str, object] = {}

    def ensure_available(self):
        return None

    def validate_symbol(self, symbol: str):
        normalized = symbol.strip().upper()
        if normalized not in self._cache:
            from triggertrade.instruments import CatalogError, instrument_from_bybit

            response = self._client.linear_instrument_metadata(normalized)
            items = response.result.get("list") or []
            if not items:
                raise CatalogError("instrument is not present in Bybit Demo catalog")
            instrument = instrument_from_bybit(
                items[0],
                updated_at=datetime.now(UTC).isoformat(),
            )
            if not instrument.is_tradeable:
                raise CatalogError("instrument is not tradeable")
            self._cache[normalized] = instrument
        return self._cache[normalized]

    def metadata_for_symbol(self, symbol: str):
        from triggertrade.instruments import instrument_to_metadata

        return instrument_to_metadata(self.validate_symbol(symbol))


def main() -> int:
    from triggertrade.services.process_roles import ProcessRoleError, run_process_role

    env = merged_runtime_env()
    try:
        return run_process_role(env)
    except (ConfigError, ProcessRoleError) as exc:
        print(f"triggertrade runtime refused to start: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
