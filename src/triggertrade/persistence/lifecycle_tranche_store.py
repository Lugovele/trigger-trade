"""Durable tranche ledger with its Order Events, Set sync and close authority."""

from __future__ import annotations

from dataclasses import dataclass

from triggertrade.execution.canonical_port import ExecutionRole
from triggertrade.lifecycle_tranche_ledger import LedgerStep, TrancheLedger

from .durable_messages import DurableMessageStore
from .lifecycle_close_authority_store import LifecycleCloseAuthorityStore
from .lifecycle_order_event_store import LifecycleOrderEventStore
from .lifecycle_set_sync_store import LifecycleSetSyncStore
from .postgres import OwnerStateStore


_OWNER = "Lifecycle"
_STATE_TYPE = "LIFECYCLE_TRANCHE"


@dataclass(frozen=True)
class StoredTranche:
    ledger: TrancheLedger
    record_revision: int


class LifecycleTrancheStore:
    """One step of a tranche is one transaction: ledger, events and messages together."""

    def __init__(self, connection) -> None:
        self._connection = connection
        self._state = OwnerStateStore(connection)
        self._events = LifecycleOrderEventStore(connection)
        self._messages = DurableMessageStore(connection)
        self._set_sync = LifecycleSetSyncStore(connection)
        self._close = LifecycleCloseAuthorityStore(connection)

    def create(self, ledger: TrancheLedger) -> bool:
        if self.get(tranche_id=ledger.tranche_id) is not None:
            return False
        _, inserted = self._state.put_if_absent(
            owner=_OWNER, state_type=_STATE_TYPE, state_id=ledger.tranche_id, payload=ledger.to_payload()
        )
        return inserted

    def get(self, *, tranche_id: str, for_update: bool = False) -> StoredTranche | None:
        if for_update:
            with self._connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT 1 FROM triggertrade_owner_state_records
                    WHERE owner = %s AND state_type = %s AND state_id = %s
                    FOR UPDATE
                    """,
                    (_OWNER, _STATE_TYPE, tranche_id),
                )
        record = self._state.get(owner=_OWNER, state_type=_STATE_TYPE, state_id=tranche_id)
        return None if record is None else StoredTranche(TrancheLedger.from_payload(record.payload), record.revision)

    def list_open(self) -> tuple[TrancheLedger, ...]:
        return self._list("state NOT IN ('SUBMISSION_FAILED', 'CANCELLED_ZERO_FILL', 'CLOSED')")

    def list_failed_dispatches(self) -> tuple[TrancheLedger, ...]:
        """Failed submissions that had sent a create call."""

        return self._list("state = 'SUBMISSION_FAILED' AND failed_cutpoint_id IS NOT NULL")

    def _list(self, condition: str) -> tuple[TrancheLedger, ...]:
        with self._connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT state_id FROM (
                    SELECT state_id, created_at,
                        payload_json #>> '{{lifecycle_tranche,state}}' AS state,
                        payload_json #>> '{{lifecycle_tranche,failed_cutpoint_id}}' AS failed_cutpoint_id
                    FROM triggertrade_owner_state_records
                    WHERE owner = %s AND state_type = %s
                ) AS tranches
                WHERE {condition}
                ORDER BY created_at, state_id
                """,
                (_OWNER, _STATE_TYPE),
            )
            ids = [str(row[0]) for row in cursor.fetchall()]
        stored = (self.get(tranche_id=item) for item in ids)
        return tuple(item.ledger for item in stored if item is not None)

    def save(self, stored: StoredTranche, step: LedgerStep) -> None:
        before, after = stored.ledger, step.ledger
        if after == before and not step.events:
            return
        if after.close_intent_id is not None and before.close_intent_id is None:
            self._acquire_close(after, at=step.events[-1].body["occurred_at"])
        self._state.compare_and_set(
            owner=_OWNER,
            state_type=_STATE_TYPE,
            state_id=after.tranche_id,
            expected_revision=stored.record_revision,
            payload=after.to_payload(),
        )
        if after.state == "CLOSED":
            self._close.resolve_intent(
                close_intent_id=after.close_intent_id, resolved_at=step.events[-1].body["occurred_at"]
            )
        for event in step.events:
            self._publish(event.payload)

    def _publish(self, payload: dict) -> None:
        body = payload["order_event"]
        self._events.append(payload)
        self._messages.append_outbox(
            message_id=body["event_id"],
            producer="Lifecycle",
            consumer="Portfolio",
            message_type="ORDER_EVENT",
            message_version="7",
            payload=payload,
            aggregate_id=body["tranche_id"],
            correlation_id=body["decision_cycle_id"],
            dedupe_key=f"ORDER_EVENT:{body['tranche_id']}:{body['lifecycle_revision']}",
        )
        self._set_sync.publish_from_order_event(payload)

    def _acquire_close(self, ledger: TrancheLedger, *, at: str) -> None:
        first_exit = next(item for item in ledger.executions if item.role is not ExecutionRole.ENTRY)
        payload = ledger.to_payload()["lifecycle_tranche"]
        self._close.acquire_or_join(
            tranche_id=ledger.tranche_id,
            cause_event_id=first_exit.execution_id,
            cause_type=first_exit.role.value,
            received_at=at,
            native_side="Sell" if ledger.direction == "LONG" else "Buy",
            confirmed_target_quantity=payload["close_basis"],
            close_commitment_quantity_basis=payload["close_basis"],
            entry_order_ids=(ledger.client_order_id,),
            protection_child_ids=(f"{ledger.client_order_id}:TP", f"{ledger.client_order_id}:SL"),
        )


__all__ = ["LifecycleTrancheStore", "StoredTranche"]
