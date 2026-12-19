"""Isolated PostgreSQL checks for v1.2.17 admission primitives.

Requires an explicitly designated local triggertrade_v1217_test database.
Never uses the ordinary runtime DSN as an implicit test target.
"""

from __future__ import annotations

import os
import uuid

import pytest

from triggertrade.persistence.postgres import (
    OwnerStateStore, PostgresConnectionFactory, PostgresUnitOfWork,
    apply_postgres_migrations,
)
from triggertrade.persistence.v1217_atomic_admission import V1217AdmissionError, V1217AtomicAdmissionStore
from triggertrade.persistence.v1217_hold_store import V1217HoldError, V1217HoldStore
from tests.unit.test_v1217_situation_position import _handoff


psycopg = pytest.importorskip("psycopg")


@pytest.fixture
def test_factory():
    dsn = os.environ.get("TRIGGERTRADE_V1217_TEST_DSN")
    if not dsn:
        pytest.skip("TRIGGERTRADE_V1217_TEST_DSN is not configured")
    parts = psycopg.conninfo.conninfo_to_dict(dsn)
    if os.environ.get("PGHOSTADDR") or os.environ.get("PGSERVICE"):
        pytest.fail("libpq endpoint indirection is not allowed for v1.2.17 database tests")
    if (
        parts.get("dbname") != "triggertrade_v1217_test"
        or parts.get("host") not in {"127.0.0.1", "localhost", "::1"}
        or parts.get("port") != "55432"
        or parts.get("hostaddr") is not None
        or parts.get("service") is not None
    ):
        pytest.fail("v1.2.17 PostgreSQL tests require the dedicated local triggertrade_v1217_test database")
    schema = "tt_v1217_adm_" + uuid.uuid4().hex[:16]
    apply_postgres_migrations(dsn=dsn, schema=schema)
    try:
        yield PostgresConnectionFactory(dsn=dsn, schema=schema)
    finally:
        # Only this fixture's unique schema inside the designated test DB.
        with psycopg.connect(dsn, autocommit=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute(f'DROP SCHEMA "{schema}" CASCADE')


def test_hold_is_durable_exclusive_and_replay_safe(test_factory):
    with PostgresUnitOfWork(test_factory) as uow:
        V1217HoldStore(uow.connection).create(authorization_id="auth", order_spec_id="spec")
    with PostgresUnitOfWork(test_factory) as uow:
        V1217HoldStore(uow.connection).consume(authorization_id="auth", order_spec_id="spec")
    with PostgresUnitOfWork(test_factory) as uow:
        holds = V1217HoldStore(uow.connection)
        holds.consume(authorization_id="auth", order_spec_id="spec")
        with pytest.raises(V1217HoldError):
            holds.consume(authorization_id="auth", order_spec_id="different")


def test_revoked_and_expired_holds_cannot_be_consumed(test_factory):
    with PostgresUnitOfWork(test_factory) as uow:
        holds = V1217HoldStore(uow.connection)
        holds.create(authorization_id="revoked", order_spec_id="spec")
        holds.revoke(authorization_id="revoked")
        holds.create(authorization_id="expired", order_spec_id="spec", expires_at="2020-01-01T00:00:00Z")
    with PostgresUnitOfWork(test_factory) as uow:
        holds = V1217HoldStore(uow.connection)
        with pytest.raises(V1217HoldError, match="not active"):
            holds.consume(authorization_id="revoked", order_spec_id="spec")
        with pytest.raises(V1217HoldError, match="expired"):
            holds.consume(authorization_id="expired", order_spec_id="spec")


def test_admission_governance_and_situation_currentness_use_database_state(test_factory):
    handoff = _handoff()
    body = handoff["market_handoff"]
    with PostgresUnitOfWork(test_factory) as uow:
        states = OwnerStateStore(uow.connection)
        states.put_if_absent(
            owner="SET", state_type="SET_V1217_SITUATION", state_id=body["set_result_id"],
            payload={"set_v1217_situation": {"handoff": handoff}},
        )
        states.put_if_absent(
            owner="SET", state_type="SET_V1217_PRE_ADMISSION_VALIDITY", state_id=body["set_result_id"],
            payload={"set_v1217_validity": {
                "status": "VALID", "set_result_id": body["set_result_id"],
                "decision_cycle_id": body["decision_cycle_id"],
                "source_event_id": "synthetic-valid", "evaluated_at": body["snapshot"]["matched_at"],
            }},
        )
        states.put_if_absent(
            owner="SET", state_type="V1217_EFFECTIVE_CONFIGURATION", state_id="current",
            payload={"v1217_effective_configuration": {
                "status": "AUTHORIZED", "configuration_id": "set-config",
                "configuration_version": "v1", "configuration_content_digest": "a" * 64,
            }},
        )
    with PostgresUnitOfWork(test_factory) as uow:
        admission = V1217AtomicAdmissionStore(uow.connection)
        admission._require_governed("SET", "set-config", "v1", "a" * 64)
        admission._require_current_situation(body["set_result_id"], body["decision_cycle_id"])
        with pytest.raises(V1217AdmissionError, match="not currently authorized"):
            admission._require_governed("SET", "set-config", "v2", "a" * 64)
    with PostgresUnitOfWork(test_factory) as uow:
        OwnerStateStore(uow.connection).put_if_absent(
            owner="SET", state_type="SET_V1217_INVALIDATED", state_id=body["set_result_id"],
            payload={"reason": "synthetic-test"},
        )
    with PostgresUnitOfWork(test_factory) as uow:
        with pytest.raises(V1217AdmissionError, match="invalidated"):
            V1217AtomicAdmissionStore(uow.connection)._require_current_situation(
                body["set_result_id"], body["decision_cycle_id"],
            )
