"""Exclusive ownership of the PostgreSQL schema of the canonical chain demo process.

docs/architecture/CANONICAL_DEMO_RUNTIME_PLAN_V1.md section 2.5 (SEC-007 / SEC-028, R3):

- the canonical chain runs on its own schema, never `public` and never the ordinary worker schema;
- one process owns it through a session-level advisory lock held on a dedicated connection with
  TCP keepalives; the lock is taken before migrating, and a lost lock is never taken again;
- a schema that already holds TriggerTrade tables but no `CANONICAL_SCHEMA_OWNER` marker is refused;
- the ordinary trading worker refuses a schema that carries the marker.

Failures are described by type and place only (`describe_failure`); no exception text is logged.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from hashlib import sha256
import logging
from typing import Any

from triggertrade.config import ConfigError
from triggertrade.persistence.postgres import (
    OwnerStateStore,
    PostgresConnectionFactory,
    PostgresUnitOfWork,
)
from triggertrade.services.canonical_execution import describe_failure


_LOGGER = logging.getLogger(__name__)

CANONICAL_SCHEMA_ENV = "TRIGGERTRADE_CANONICAL_POSTGRES_SCHEMA"
ORDINARY_SCHEMA_ENV = "TRIGGERTRADE_POSTGRES_SCHEMA"
CANONICAL_SCHEMA_OWNER = "CANONICAL_SCHEMA_OWNER"
MARKER_OWNER = "Canonical-Chain"
MARKER_STATE_ID = "canonical-chain-demo"
LOCK_APPLICATION_NAME = "triggertrade-canonical-demo-lock"
_OWNER_TABLE = "triggertrade_owner_state_records"
_TABLE_PREFIX = "triggertrade"


class CanonicalSchemaClaimed(RuntimeError):
    """The ordinary worker met a schema owned by the canonical chain; it must stop."""


def canonical_lock_key(schema: str) -> int:
    """Stable signed 64-bit advisory lock key of `canonical:<schema>`."""

    digest = sha256(f"canonical:{schema}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


def _lock_parts(key: int) -> tuple[int, int]:
    """`pg_locks` shows a bigint advisory key as classid (high 32 bits) and objid (low 32 bits)."""

    unsigned = key & 0xFFFFFFFFFFFFFFFF
    return unsigned >> 32, unsigned & 0xFFFFFFFF


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def schema_has_triggertrade_tables(connection: Any, schema: str) -> bool:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT EXISTS (SELECT 1 FROM information_schema.tables"
            " WHERE table_schema = %s AND left(table_name, %s) = %s)",
            (schema, len(_TABLE_PREFIX), _TABLE_PREFIX),
        )
        return bool(cursor.fetchone()[0])


def schema_has_canonical_marker(connection: Any, schema: str | None = None) -> bool:
    """True when the owner-state table of the schema (or of the search path) holds the marker."""

    table = _OWNER_TABLE if schema is None else f"{_quote(schema)}.{_OWNER_TABLE}"
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass(%s) IS NOT NULL", (table,))
        if not cursor.fetchone()[0]:
            return False
        cursor.execute(f"SELECT EXISTS (SELECT 1 FROM {table} WHERE state_type = %s)", (CANONICAL_SCHEMA_OWNER,))
        return bool(cursor.fetchone()[0])


def write_canonical_marker(factory: PostgresConnectionFactory) -> None:
    """Idempotent marker row; its payload never changes, so a restart writes nothing new."""

    with PostgresUnitOfWork(factory) as uow:
        OwnerStateStore(uow.connection).put_if_absent(
            owner=MARKER_OWNER,
            state_type=CANONICAL_SCHEMA_OWNER,
            state_id=MARKER_STATE_ID,
            payload={"owner_process": "canonical-chain-demo", "schema": factory.schema},
        )


def canonical_schema_from_env(env: Mapping[str, str]) -> str:
    """The dedicated canonical schema; refused when missing, `public` or the ordinary schema."""

    from triggertrade.persistence.postgres import PostgresPersistenceError, _validate_identifier

    schema = str(env.get(CANONICAL_SCHEMA_ENV) or "").strip()
    if not schema:
        raise ConfigError(f"{CANONICAL_SCHEMA_ENV} is required for the canonical chain demo")
    try:
        _validate_identifier(schema, field="canonical PostgreSQL schema")
    except PostgresPersistenceError as exc:
        raise ConfigError(f"{CANONICAL_SCHEMA_ENV} must be a safe PostgreSQL identifier") from exc
    ordinary = str(env.get(ORDINARY_SCHEMA_ENV) or "public").strip()
    if schema.lower() == "public":
        raise ConfigError(f"{CANONICAL_SCHEMA_ENV} must not be the public schema")
    if schema.lower() == ordinary.lower():
        raise ConfigError(f"{CANONICAL_SCHEMA_ENV} must differ from {ORDINARY_SCHEMA_ENV}")
    return schema


class CanonicalSchemaLock:
    """Session-level advisory lock on its own autocommit connection with TCP keepalives.

    `held()` checks `pg_locks` for the own backend; any failure answers False. The lock is never
    taken again after it was lost: the process must stop.
    """

    def __init__(self, *, dsn: str, schema: str, connect: Callable[..., Any] | None = None) -> None:
        self._dsn = dsn
        self._schema = schema
        self._connect = connect
        self.key = canonical_lock_key(schema)
        self._connection: Any = None
        self._acquired = False
        self._lost = False
        self.backend_pid: int | None = None

    @property
    def schema(self) -> str:
        return self._schema

    @property
    def connection(self) -> Any:
        return self._connection

    def acquire(self) -> bool:
        if self._acquired or self._lost:
            raise RuntimeError("the canonical schema lock is taken once per process")
        connect = self._connect
        if connect is None:
            import psycopg

            connect = psycopg.connect
        self._connection = connect(
            self._dsn,
            autocommit=True,
            keepalives=1,
            keepalives_idle=30,
            keepalives_interval=10,
            keepalives_count=3,
            application_name=LOCK_APPLICATION_NAME,
        )
        try:
            with self._connection.cursor() as cursor:
                cursor.execute("SELECT pg_try_advisory_lock(%s), pg_backend_pid()", (self.key,))
                taken, pid = cursor.fetchone()
        except Exception:
            self.close()
            raise
        if not taken:
            self.close()
            return False
        self._acquired = True
        self.backend_pid = int(pid)
        return True

    def held(self) -> bool:
        if not self._acquired or self._lost or self._connection is None:
            return False
        classid, objid = _lock_parts(self.key)
        try:
            with self._connection.cursor() as cursor:
                cursor.execute(
                    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted"
                    " AND pid = pg_backend_pid() AND classid = %s::bigint::oid AND objid = %s::bigint::oid"
                    " AND objsubid = 1"
                    " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())",
                    (classid, objid),
                )
                held = cursor.fetchone()[0] == 1
        except Exception as exc:  # noqa: BLE001 - a broken lock connection is a lost lock.
            _LOGGER.error("canonical schema lock check failed: %s", describe_failure(exc))
            held = False
        if not held:
            self._lost = True
        return held

    def close(self) -> None:
        connection, self._connection = self._connection, None
        if self._acquired:
            self._lost = True
        if connection is not None:
            try:
                connection.close()
            except Exception as exc:  # noqa: BLE001 - closing releases the session lock anyway.
                _LOGGER.warning("canonical schema lock connection did not close cleanly: %s", describe_failure(exc))


def claim_canonical_schema(*, dsn: str, schema: str, migrate: Callable[..., Any]) -> CanonicalSchemaLock:
    """Lock, check ownership, migrate, mark. Raises ConfigError on refusal; the lock is released then."""

    lock = CanonicalSchemaLock(dsn=dsn, schema=schema)
    if not lock.acquire():
        raise ConfigError(f"canonical schema {schema} is owned by another running process")
    try:
        if schema_has_triggertrade_tables(lock.connection, schema) and not schema_has_canonical_marker(
            lock.connection, schema
        ):
            raise ConfigError(
                f"schema {schema} already holds TriggerTrade tables without the {CANONICAL_SCHEMA_OWNER} marker"
            )
        migrate(dsn=dsn, schema=schema)
        write_canonical_marker(PostgresConnectionFactory(dsn=dsn, schema=schema))
        if not lock.held():
            raise ConfigError(f"canonical schema lock of {schema} was lost during start")
    except BaseException:
        lock.close()
        raise
    return lock


# Ordinary worker side ---------------------------------------------------------------------------


def refuse_canonical_schema(*, dsn: str, schema: str) -> None:
    """The ordinary worker refuses a schema carrying the canonical owner marker (checked before migrating)."""

    import psycopg

    with psycopg.connect(dsn, autocommit=True) as connection:
        marked = schema_has_canonical_marker(connection, schema)
    if marked:
        raise ConfigError(
            f"PostgreSQL schema {schema} belongs to the canonical chain demo; the ordinary worker refuses it"
        )


class OrdinaryWorkerConnectionFactory(PostgresConnectionFactory):
    """Connection factory of the ordinary worker's message client.

    Every connection checks the schema for the canonical owner marker before it is used, so the
    first claim of every worker cycle fails closed once the canonical chain owns the schema.
    """

    def connect(self):
        connection = super().connect()
        try:
            marked = schema_has_canonical_marker(connection)
        except BaseException:
            connection.close()
            raise
        if marked:
            connection.close()
            raise CanonicalSchemaClaimed(
                f"PostgreSQL schema {self.schema} belongs to the canonical chain demo; the ordinary worker stops"
            )
        return connection


__all__ = [
    "CANONICAL_SCHEMA_ENV",
    "CANONICAL_SCHEMA_OWNER",
    "CanonicalSchemaClaimed",
    "CanonicalSchemaLock",
    "OrdinaryWorkerConnectionFactory",
    "canonical_lock_key",
    "canonical_schema_from_env",
    "claim_canonical_schema",
    "refuse_canonical_schema",
    "schema_has_canonical_marker",
    "schema_has_triggertrade_tables",
    "write_canonical_marker",
]
