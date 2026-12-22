"""Stage A launcher on PostgreSQL: the process built by the real builder over a scripted demo venue.

The venue is a scripted fake behind the real demo guard (no network). These tests cover the
process-level properties of plan section 3; a full scripted live-market day (account LIVE, day
proven, unexplained position, CREATES_NOT_ENABLED entry) is covered by the chain tests over the
simulated exchange (test_canonical_chain*.py, test_canonical_chain_demo_gate.py), not here.
"""

from __future__ import annotations

from contextlib import contextmanager
import os
import uuid

import pytest

psycopg = pytest.importorskip("psycopg")

from tests.unit.canonical_demo_support import (  # noqa: E402
    FAKE_KEY,
    FAKE_SECRET,
    FakeDemoVenue,
    demo_env,
    guarded_transport,
    write_rules,
)
from triggertrade.config import ConfigError  # noqa: E402
from triggertrade.persistence import PostgresConnectionFactory, PostgresUnitOfWork, apply_postgres_migrations  # noqa: E402
from triggertrade.persistence.postgres_runtime_store import PostgresRuntimeStore  # noqa: E402
from triggertrade.services import canonical_demo_runtime as launcher  # noqa: E402
from triggertrade.services.canonical_demo_runtime import (  # noqa: E402
    CanonicalDemoOptions,
    CanonicalDemoRefused,
    build_canonical_demo_process,
)
from triggertrade.services.canonical_loop import CANONICAL_LOOP_COMPONENT  # noqa: E402
from triggertrade.services.canonical_schema_ownership import (  # noqa: E402
    CANONICAL_SCHEMA_OWNER,
    CanonicalSchemaClaimed,
    OrdinaryWorkerConnectionFactory,
    canonical_lock_key,
    schema_has_canonical_marker,
)


DSN = os.environ.get("TRIGGERTRADE_POSTGRES_DSN", "")
pytestmark = pytest.mark.skipif(not DSN, reason="TRIGGERTRADE_POSTGRES_DSN is required")
STAGE_A = CanonicalDemoOptions(bybit_demo=True, observe_only=True)


@contextmanager
def _schemas(count: int = 1):
    names = [f"tt_demo_{uuid.uuid4().hex[:12]}" for _ in range(count)]
    try:
        yield names
    finally:
        with psycopg.connect(DSN, autocommit=True) as connection:
            for name in names:
                connection.execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')


@pytest.fixture
def settings_db(tmp_path):
    path = tmp_path / "settings.sqlite3"
    write_rules(path)
    return path


def _env(settings_db, schema: str, **overrides):
    return demo_env(
        settings_db,
        TRIGGERTRADE_POSTGRES_DSN=DSN,
        TRIGGERTRADE_CANONICAL_POSTGRES_SCHEMA=schema,
        TRIGGERTRADE_POSTGRES_SCHEMA=f"{schema}_ordinary",
        **overrides,
    )


def _build(settings_db, schema, venue=None):
    venue = venue or FakeDemoVenue()
    process = build_canonical_demo_process(_env(settings_db, schema), STAGE_A, transport=guarded_transport(venue))
    return process, venue


def _heartbeats(schema: str) -> dict:
    store = PostgresRuntimeStore(PostgresConnectionFactory(dsn=DSN, schema=schema))
    return {item.component: item for item in store.list_heartbeats()}


def test_observe_only_process_sends_no_write_and_reports_running(settings_db, caplog):
    with _schemas() as (schema,):
        process, venue = _build(settings_db, schema)
        try:
            first, second = process.run_once(), process.run_once()
            assert first.ran and second.ran
            assert second.report.blocked_reason is None
            assert set(venue.methods) == {"GET"}
            counters = process.client.transport.counters()
            assert counters.post_calls == 0 and counters.other_method_calls == 0 and counters.refused == 0
            beats = _heartbeats(schema)
            assert beats[CANONICAL_LOOP_COMPONENT].status == "RUNNING"
            assert beats[CANONICAL_LOOP_COMPONENT].metadata["transport_post_calls"] == "0"
            assert beats[launcher.LAUNCHER_COMPONENT].status == "RUNNING"
            with psycopg.connect(DSN, autocommit=True) as connection:
                assert schema_has_canonical_marker(connection, schema)
        finally:
            process.close()
        assert FAKE_KEY not in caplog.text and FAKE_SECRET not in caplog.text


def test_account_modes_and_a_read_write_key_are_accepted_only_while_entries_are_off(settings_db, monkeypatch):
    def venue():
        fake = FakeDemoVenue()
        fake.margin_mode, fake.read_only, fake.position_indexes = "REGULAR_MARGIN", 0, (0,)
        return fake

    with _schemas(2) as (observing, entering):
        process, fake = _build(settings_db, observing, venue())
        try:
            assert process.run_once().ran
            assert process.facts.mode_proven("SOLUSDT")
            assert set(fake.methods) == {"GET"}
            metadata = _heartbeats(observing)[CANONICAL_LOOP_COMPONENT].metadata
            assert metadata["margin_mode"] == "REGULAR_MARGIN"
            assert metadata["position_modes"].startswith("ONE_WAY=")
        finally:
            process.close()

        monkeypatch.setattr(launcher, "ENTRIES_ENABLED", True)
        process, _ = _build(settings_db, entering, venue())
        try:
            process.facts.refresh(force=True)
            assert not process.facts.mode_proven("SOLUSDT")
        finally:
            process.close()


def test_second_launcher_is_refused_before_migrating(settings_db, monkeypatch):
    with _schemas() as (schema,):
        process, _ = _build(settings_db, schema)
        try:
            migrations = []
            monkeypatch.setattr(launcher, "apply_postgres_migrations", lambda **kwargs: migrations.append(kwargs))
            with pytest.raises(CanonicalDemoRefused) as info:
                _build(settings_db, schema)
            assert info.value.reason_code == "SCHEMA_NOT_OWNED"
            assert migrations == []
            assert process.lock.held()
        finally:
            process.close()


def test_schema_with_ordinary_tables_and_no_marker_is_refused(settings_db):
    with _schemas() as (schema,):
        apply_postgres_migrations(dsn=DSN, schema=schema)
        with pytest.raises(CanonicalDemoRefused) as info:
            _build(settings_db, schema)
        assert info.value.reason_code == "SCHEMA_NOT_OWNED"
        assert CANONICAL_SCHEMA_OWNER in str(info.value)
        # The refused launcher released its lock.
        with psycopg.connect(DSN, autocommit=True) as connection:
            assert connection.execute("SELECT pg_try_advisory_lock(%s)", (canonical_lock_key(schema),)).fetchone()[0]


def test_a_restart_on_its_own_marked_schema_is_accepted(settings_db):
    with _schemas() as (schema,):
        process, _ = _build(settings_db, schema)
        process.close()
        again, _ = _build(settings_db, schema)
        try:
            assert again.run_once().ran
        finally:
            again.close()


def test_dropped_lock_connection_stops_the_process(settings_db):
    with _schemas() as (schema,):
        process, _ = _build(settings_db, schema)
        try:
            with psycopg.connect(DSN, autocommit=True) as admin:
                admin.execute("SELECT pg_terminate_backend(%s)", (process.lock.backend_pid,))
            cycle = process.run_once()
            assert (cycle.ran, cycle.stopped_reason) == (False, "SCHEMA_LOCK_LOST")
            assert CANONICAL_LOOP_COMPONENT not in _heartbeats(schema)
            assert process.run_forever(launcher.threading.Event()) == launcher.EXIT_STOPPED
            assert not process.lock.held()
        finally:
            process.close()


def test_ordinary_worker_refuses_the_marked_schema(settings_db, tmp_path):
    from triggertrade.services.runtime import build_canonical_runtime_from_env

    with _schemas(2) as (schema, ordinary):
        process, _ = _build(settings_db, schema)
        process.close()
        worker_env = {
            **_env(settings_db, schema),
            "TRIGGERTRADE_POSTGRES_SCHEMA": schema,
            "TRIGGERTRADE_RUNTIME_DB_PATH": str(tmp_path / "worker.sqlite3"),
        }
        with pytest.raises(ConfigError, match="belongs to the canonical chain demo"):
            build_canonical_runtime_from_env(worker_env)
        from triggertrade.services.runtime import LEGACY_DEMO_FUTURES_RUNTIME_OPT_IN, build_legacy_demo_futures_runtime_from_env

        with pytest.raises(ConfigError, match="belongs to the canonical chain demo"):
            build_legacy_demo_futures_runtime_from_env({**worker_env, LEGACY_DEMO_FUTURES_RUNTIME_OPT_IN: "1"})

        # A worker that started earlier on a schema stops at its next cycle once the marker appears.
        worker = build_canonical_runtime_from_env({**worker_env, "TRIGGERTRADE_POSTGRES_SCHEMA": ordinary})
        worker.process_once()
        factory = PostgresConnectionFactory(dsn=DSN, schema=ordinary)
        with PostgresUnitOfWork(factory) as uow:
            uow.connection.execute(
                "INSERT INTO triggertrade_owner_state_records"
                " (owner, state_type, state_id, revision, payload_json, payload_digest)"
                " VALUES ('Canonical-Chain', %s, 'canonical-chain-demo', 1, '{}'::jsonb, 'x')",
                (CANONICAL_SCHEMA_OWNER,),
            )
        with pytest.raises(CanonicalSchemaClaimed):
            worker.process_once()
        with pytest.raises(CanonicalSchemaClaimed):
            OrdinaryWorkerConnectionFactory(dsn=DSN, schema=ordinary).connect()


def test_network_outage_gives_missing_facts_not_blocked(settings_db, caplog):
    with _schemas() as (schema,):
        process, venue = _build(settings_db, schema)
        try:
            assert process.run_once().ran
            venue.outage.add("*")
            for _ in range(3):
                cycle = process.run_once()
                assert cycle.ran
                assert cycle.report.blocked_reason is None
            assert sum(items.get("tape_failures", 0) for items in process.source.counters().values()) > 0
            beats = _heartbeats(schema)
            assert beats[CANONICAL_LOOP_COMPONENT].status != "BLOCKED"
            assert int(beats[CANONICAL_LOOP_COMPONENT].metadata["transport_failed"]) > 0
            assert process.client.transport.counters().post_calls == 0
        finally:
            process.close()
        assert FAKE_KEY not in caplog.text and FAKE_SECRET not in caplog.text
