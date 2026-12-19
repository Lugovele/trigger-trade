"""Version-isolated Portfolio hold state used at v1.2.17 admission.

All calls share the caller's PostgreSQL transaction. A hold is created only
after a durable Submit Authorized record; admission consumes it at most once.
"""

from __future__ import annotations

from datetime import datetime
import json

from triggertrade.canonical_json import canonical_json_digest

from .postgres import OwnerStateStore, PostgresPersistenceError


class V1217HoldError(PostgresPersistenceError):
    pass


class V1217HoldStore:
    def __init__(self, connection) -> None:
        self._connection = connection
        self._states = OwnerStateStore(connection)

    def create(self, *, authorization_id: str, order_spec_id: str, expires_at: str | None = None) -> None:
        payload = {"v1217_hold": {
            "authorization_id": authorization_id, "order_spec_id": order_spec_id,
            "status": "ACTIVE", "expires_at": expires_at,
            "consumed_order_spec_id": None,
        }}
        self._states.put_if_absent(
            owner="Portfolio", state_type="V1217_HOLD_STATUS",
            state_id=authorization_id, payload=payload,
        )

    def consume(self, *, authorization_id: str, order_spec_id: str) -> None:
        record = self._locked(authorization_id)
        body = record.payload["v1217_hold"]
        if body["authorization_id"] != authorization_id or body["order_spec_id"] != order_spec_id:
            raise V1217HoldError("Portfolio hold identity differs")
        if body["status"] == "CONSUMED":
            if body["consumed_order_spec_id"] == order_spec_id:
                return
            raise V1217HoldError("Portfolio hold was consumed by another order")
        if body["status"] != "ACTIVE":
            raise V1217HoldError("Portfolio hold is not active")
        expiry = body["expires_at"]
        if expiry is not None:
            with self._connection.cursor() as cursor:
                cursor.execute("SELECT clock_timestamp()")
                now = cursor.fetchone()[0]
            if now >= datetime.fromisoformat(expiry.replace("Z", "+00:00")):
                raise V1217HoldError("Portfolio hold expired")
        new_body = dict(body, status="CONSUMED", consumed_order_spec_id=order_spec_id)
        self._states.compare_and_set(
            owner="Portfolio", state_type="V1217_HOLD_STATUS",
            state_id=authorization_id, expected_revision=record.revision,
            payload={"v1217_hold": new_body},
        )

    def revoke(self, *, authorization_id: str) -> None:
        record = self._locked(authorization_id)
        body = record.payload["v1217_hold"]
        if body["status"] == "REVOKED":
            return
        if body["status"] != "ACTIVE":
            raise V1217HoldError("admitted hold cannot be revoked as unconsumed")
        self._states.compare_and_set(
            owner="Portfolio", state_type="V1217_HOLD_STATUS",
            state_id=authorization_id, expected_revision=record.revision,
            payload={"v1217_hold": dict(body, status="REVOKED")},
        )

    def require_consumed(self, *, authorization_id: str, order_spec_id: str) -> None:
        body = self._locked(authorization_id).payload["v1217_hold"]
        if (
            body["authorization_id"] != authorization_id
            or body["order_spec_id"] != order_spec_id
            or body["status"] != "CONSUMED"
            or body["consumed_order_spec_id"] != order_spec_id
        ):
            raise V1217HoldError("Portfolio hold is not consumed for this order")
        if body["expires_at"] is not None:
            with self._connection.cursor() as cursor:
                cursor.execute("SELECT clock_timestamp()")
                now = cursor.fetchone()[0]
            if now >= datetime.fromisoformat(body["expires_at"].replace("Z", "+00:00")):
                raise V1217HoldError("Portfolio hold expired before dispatch")

    def _locked(self, authorization_id: str):
        with self._connection.cursor() as cursor:
            cursor.execute(
                """SELECT owner, state_type, state_id, revision, payload_json::text, payload_digest
                   FROM triggertrade_owner_state_records
                   WHERE owner = 'Portfolio' AND state_type = 'V1217_HOLD_STATUS'
                     AND state_id = %s FOR UPDATE""", (authorization_id,),
            )
            row = cursor.fetchone()
        if row is None:
            raise V1217HoldError("Portfolio hold state is absent")
        from .postgres import OwnerStateRecord
        payload = json.loads(str(row[4]))
        if canonical_json_digest(payload) != str(row[5]):
            raise V1217HoldError("Portfolio hold state digest differs")
        return OwnerStateRecord(
            owner=str(row[0]), state_type=str(row[1]), state_id=str(row[2]),
            revision=int(row[3]), payload=payload, payload_digest=str(row[5]),
        )
