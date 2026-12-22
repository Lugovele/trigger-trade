"""Full canonical chain on PostgreSQL with the simulated exchange and scripted market situations."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import os
import uuid

import psycopg
import pytest

from triggertrade.backtest.models import HistoricalCandle
from triggertrade.canonical_json import canonical_json_digest
from triggertrade.execution.canonical_port import HardExecutionFacts
from triggertrade.execution.simulated_exchange import SimulatedExchange
from triggertrade.persistence import PostgresConnectionFactory, PostgresUnitOfWork, apply_postgres_migrations
from triggertrade.persistence.lifecycle_tranche_store import LifecycleTrancheStore
from triggertrade.persistence.portfolio_accounting_day_store import PortfolioAccountingDayStore
from triggertrade.persistence.portfolio_state_store import PortfolioStateStore
from triggertrade.persistence.postgres_runtime_store import PostgresRuntimeStore
from triggertrade.portfolio_accounting_day import accounting_day_window
from triggertrade.services.canonical_chain import ChainConfiguration
from triggertrade.services.canonical_loop import CanonicalLoop
from triggertrade.services.canonical_situation import Situation
from triggertrade.services.research_backtest_execution import _load_certified_trading_rules
from triggertrade.set_engine import DirectionResolutionScope, TriggerResult
from triggertrade.set_engine.cancellation import F013PredicateObservation, F013PredicateStatus
from tests.unit.test_capital_grants import venue_facts
from tests.unit.test_set_handler_b5b import _handoff_facts, _long_classifier, _request
from tests.unit.test_set_scope import configuration_binding


PORTFOLIO = "portfolio-test"
SYMBOL = "SOLUSDT"
START = datetime(2026, 9, 21, 9, 0, tzinfo=UTC)
STEP = timedelta(minutes=5)


class ScriptedSituations:
    """Market facts by symbol and cutoff; a missing entry means that the trigger is FALSE."""

    def __init__(self) -> None:
        self.matches: set[tuple[str, datetime]] = set()
        self.trigger: dict[tuple[str, datetime], TriggerResult] = {}
        self.btc_score: str | None = "0"
        self.btc_score_at: dict[datetime, str] = {}
        self.evaluated: list[tuple[str, datetime]] = []
        # Cutoffs whose data is missing (v1.2.20 section 4); a refresh delivers those in `arrives`.
        self.missing: set[datetime] = set()
        self.arrives: set[datetime] = set()
        self.refreshed: list[tuple[str, datetime]] = []
        # Evaluations of (symbol, cutoff) that still find no market facts before they arrive.
        self.inputs_late: dict[tuple[str, datetime], int] = {}

    def refresh(self, *, symbol: str, cutoff: datetime) -> None:
        self.refreshed.append((symbol, cutoff))
        if cutoff in self.arrives:
            self.missing.discard(cutoff)

    def evaluate(self, *, symbol: str, cutoff: datetime) -> Situation:
        self.evaluated.append((symbol, cutoff))
        if self.inputs_late.get((symbol, cutoff), 0) > 0:
            self.inputs_late[(symbol, cutoff)] -= 1
            return Situation(
                symbol=symbol,
                cutoff=cutoff,
                formation_predicate=TriggerResult.UNAVAILABLE,
                evidence_digest=canonical_json_digest({"symbol": symbol, "cutoff": cutoff.isoformat(), "late": True}),
                reason_code="MARKET_INPUTS_UNAVAILABLE",
            )
        matched = (symbol, cutoff) in self.matches
        default = TriggerResult.TRUE if matched else TriggerResult.FALSE
        return Situation(
            symbol=symbol,
            cutoff=cutoff,
            formation_predicate=self.trigger.get((symbol, cutoff), default),
            evidence_digest=canonical_json_digest({"symbol": symbol, "cutoff": cutoff.isoformat()}),
            request=_match(symbol, cutoff) if matched else None,
        )

    def pending_observations(self, *, symbol, cutoff, condition_ids):
        if cutoff in self.missing:
            return None
        score = self.btc_score_at.get(cutoff, self.btc_score)
        available = score is not None
        return tuple(
            F013PredicateObservation(
                condition_id=condition_id,
                status=F013PredicateStatus.AVAILABLE if available else F013PredicateStatus.UNAVAILABLE,
                observed_value=score,
                evidence_digest="d" * 64 if available else None,
                evidence_effective_at=_text(cutoff) if available else None,
            )
            for condition_id in condition_ids
        )


def _match(symbol: str, cutoff: datetime):
    at = _text(cutoff)
    facts = _handoff_facts()
    levels = [
        replace(level, formed_at=at, confirmed_at=at, available_at=at) for level in facts.reference_levels
    ]
    levels.append(
        replace(levels[0], level_id="level-target", price="102", relative_position="ABOVE_REFERENCE")
    )
    levels.append(replace(levels[0], level_id="level-stop", level_type="SWING_LOW", price="98"))
    facts = replace(
        facts,
        symbol=symbol,
        created_at=at,
        matched_at=at,
        market_snapshot_at=at,
        market_snapshot_id=f"snapshot-{symbol}-{at}",
        reference_price_observed_at=at,
        metadata_as_of=at,
        reference_levels=tuple(levels),
    )
    request = _request(
        direction_scope=DirectionResolutionScope.F005_GOVERNED,
        classifier_inputs=_long_classifier(),
        handoff_facts=facts,
    )
    condition = {"condition_id": "btc-context", "operator": "LTE", "threshold": "-0.70", "required": True}
    return replace(request, frozen_condition={"conditions": [condition]})


class Heartbeats:
    """The real store, which also validates the records, plus their history."""

    def __init__(self, factory: PostgresConnectionFactory) -> None:
        self.records = []
        self._store = PostgresRuntimeStore(factory)

    def record_heartbeat(self, heartbeat):
        stored = self._store.record_heartbeat(heartbeat)
        self.records.append(stored)
        return stored

    def last(self, component: str):
        return next(item for item in reversed(self.records) if item.component == component)


@dataclass
class Chain:
    factory: PostgresConnectionFactory
    exchange: SimulatedExchange
    situations: ScriptedSituations
    heartbeats: Heartbeats
    configuration: ChainConfiguration
    symbols: tuple[str, ...]
    # The owner's current choice in the settings; None means that it cannot be read.
    enabled: frozenset[str] | None = None
    loop: CanonicalLoop | None = None
    # System messages for the owner, as the chain wrote them.
    messages: list[dict] = field(default_factory=list)
    # How far the bot's clock is past the last candle: data of a cutoff is awaited for 60 seconds.
    late: timedelta = timedelta(0)
    # Observe-only (demo plan section 2.4): an entry that could be sent ends as CREATES_NOT_ENABLED.
    entries_enabled: bool = True

    def use_rules(self, **draft_changes) -> None:
        """Start a new process with another rules version."""

        rules = self.configuration.rules
        rules = replace(rules, draft=replace(rules.draft, **draft_changes))
        self.configuration = replace(self.configuration, rules=rules)
        self.restart()

    def restart(self) -> CanonicalLoop:
        """A new process: nothing survives except the database and the exchange."""

        self.loop = CanonicalLoop(
            factory=self.factory,
            configuration=self.configuration,
            situations=self.situations,
            symbols=self.symbols,
            port=self.exchange,
            account=self.exchange,
            heartbeats=self.heartbeats,
            worker_id=f"worker-{uuid.uuid4().hex[:8]}",
            entries_enabled=self.entries_enabled,
        )
        return self.loop

    def settle(self, *, cycles: int = 20):
        """Run at one point of time until three cycles in a row bring nothing new."""

        quiet = 0
        for _ in range(cycles):
            report = self.loop.run_once()
            quiet = quiet + 1 if report.idle else 0
            if quiet == 3:
                break
        return report

    def step(self, *, low: str = "100", high: str = "100", symbol: str = SYMBOL) -> None:
        """Five one-minute candles of one price range, then the loop."""

        for _ in range(5):
            opened = self.exchange.now
            for item in self.symbols:
                prices = {"open": "100", "high": "100", "low": "100", "close": "100"}
                if item == symbol:
                    prices = {"open": "100", "high": max(high, "100", key=Decimal), "low": low, "close": "100"}
                self.exchange.on_candle(
                    symbol=item,
                    candle=HistoricalCandle(
                        symbol=item,
                        category="linear",
                        timeframe="1m",
                        open_time=opened,
                        close_time=opened + timedelta(minutes=1),
                        volume=Decimal("1"),
                        turnover=Decimal("100"),
                        completed=True,
                        **{name: Decimal(value) for name, value in prices.items()},
                    ),
                )
        self.settle()

    def match_next(self, *, symbol: str = SYMBOL) -> None:
        self.situations.matches.add((symbol, self.exchange.now + STEP))

    # Facts ----------------------------------------------------------------

    def query(self, sql: str, params: tuple = ()) -> list[tuple]:
        with PostgresUnitOfWork(self.factory) as uow, uow.connection.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.fetchall()

    def ledgers(self):
        ids = self.query(
            "SELECT state_id FROM triggertrade_owner_state_records WHERE state_type = 'LIFECYCLE_TRANCHE'"
            " ORDER BY created_at, state_id"
        )
        with PostgresUnitOfWork(self.factory) as uow:
            store = LifecycleTrancheStore(uow.connection)
            return [store.get(tranche_id=row[0]).ledger for row in ids]

    def portfolio(self):
        with PostgresUnitOfWork(self.factory) as uow:
            return PortfolioStateStore(uow.connection).get_current(portfolio_id=PORTFOLIO).state

    def day(self):
        day_id = accounting_day_window(self.exchange.now).accounting_day_id
        with PostgresUnitOfWork(self.factory) as uow:
            record = PortfolioAccountingDayStore(uow.connection).get_day(
                portfolio_id=PORTFOLIO, accounting_day_id=day_id
            )
        return None if record is None else record.day

    def cycles(self) -> int:
        return self.query("SELECT count(*) FROM triggertrade_owner_state_records WHERE state_type = 'SET_RESULT'")[0][0]

    def unfinished_messages(self) -> int:
        return self.query("SELECT count(*) FROM triggertrade_outbox_messages WHERE status <> 'CONSUMED'")[0][0]

    def last_coins(self, symbol: str = SYMBOL) -> tuple[str, int]:
        return self.query(
            "SELECT action, scope_revision FROM triggertrade_coins_scope_revisions"
            " WHERE symbol = %s ORDER BY scope_revision DESC LIMIT 1",
            (symbol,),
        )[0]


@contextmanager
def running_chain(*, symbols: tuple[str, ...] = (SYMBOL,), only_enabled: str | None = None, **draft_changes):
    dsn = os.environ.get("TRIGGERTRADE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("TRIGGERTRADE_POSTGRES_DSN is not configured")
    schema = f"tt_chain_{uuid.uuid4().hex[:16]}"
    apply_postgres_migrations(dsn=dsn, schema=schema)
    try:
        rules = _load_certified_trading_rules()["TRV-R-POS-001-PR-208"]
        coins = tuple(
            replace(item, enabled=only_enabled in {None, item.symbol})
            for item in rules.draft.coins
            if item.symbol in symbols
        )
        rules = replace(rules, draft=replace(rules.draft, coins=coins, **draft_changes))
        facts = venue_facts()
        instrument = facts["instrument"]
        # The simulated account existed before the accounting day began.
        exchange = SimulatedExchange(
            instruments={
                symbol: HardExecutionFacts(
                    tick_size=Decimal(instrument["tick_size"]),
                    qty_step=Decimal(instrument["qty_step"]),
                    min_order_qty=Decimal(instrument["min_order_qty"]),
                    min_notional=Decimal(instrument["min_notional"]),
                    max_order_qty=Decimal(instrument["max_order_qty"]),
                    max_leverage=Decimal(instrument["max_leverage"]),
                    tradeable=True,
                )
                for symbol in symbols
            },
            maker_fee_rate=rules.draft.maker_fee_rate,
            taker_fee_rate=rules.draft.taker_fee_rate,
            wallet_balance=Decimal("1000"),
            now=START - timedelta(days=1),
        )
        for symbol in symbols:
            exchange.set_price(symbol=symbol, price=Decimal("100"), at=START)
        factory = PostgresConnectionFactory(dsn=dsn, schema=schema)
        chain = Chain(
            factory=factory,
            exchange=exchange,
            situations=ScriptedSituations(),
            heartbeats=Heartbeats(factory),
            configuration=ChainConfiguration(
                portfolio_id=PORTFOLIO,
                rules=rules,
                set_binding=configuration_binding(),
                venue_facts=lambda symbol: facts,
                clock=lambda: exchange.now + chain.late,
                enabled_coins=lambda: chain.enabled,
                notify=lambda **message: chain.messages.append(message),
            ),
            symbols=symbols,
            enabled=frozenset(symbols),
        )
        chain.restart()
        chain.settle()
        yield chain
    finally:
        with psycopg.connect(dsn, autocommit=True) as connection:
            connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def _text(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
