"""Fail-closed, opt-in v1.2.17 Lifecycle admission on one PostgreSQL UoW.

The caller supplies a PostgresUnitOfWork connection and must commit the returned
start gate, submission intent, and lineage together. This module never calls an
exchange. Effective-configuration authority is read from durable owner state;
no production authority publisher is installed by this module.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from triggertrade.canonical_json import canonical_json_digest
from triggertrade.contracts.v1217 import validate_market_handoff_v5

from .durable_messages import DurableMessageStore
from .lifecycle_start_gate_store import LifecycleStartGateRecord, LifecycleStartGateStore
from .lifecycle_submission_store import LifecycleSubmissionRecord, LifecycleSubmissionStore
from .order_spec_store import OrderSpecStore
from .position_construction_store import PositionConstructionStore
from .postgres import OwnerStateStore, PostgresConnectionFactory, PostgresPersistenceError, PostgresUnitOfWork
from .submit_authorization_store import SubmitAuthorizationStore
from .v1217_order_lineage import V1217OrderLineageStore
from .v1217_hold_store import V1217HoldStore


class V1217AdmissionError(PostgresPersistenceError):
    """One required durable precondition for admission was not proven."""


@dataclass(frozen=True)
class V1217Admission:
    start_gate: LifecycleStartGateRecord
    submission: LifecycleSubmissionRecord
    inserted: bool


def admit_v1217_order(
    *, factory: PostgresConnectionFactory, order_spec_id: str,
    start_gate_id: str, submission_intent_id: str,
) -> V1217Admission:
    """Canonical transaction boundary for one opt-in v1.2.17 admission."""

    with PostgresUnitOfWork(factory) as uow:
        return V1217AtomicAdmissionStore(uow.connection).admit(
            order_spec_id=order_spec_id, start_gate_id=start_gate_id,
            submission_intent_id=submission_intent_id,
        )


class V1217AtomicAdmissionStore:
    """Prepare one Lifecycle intent after locked, persisted identity checks.

    The Set monitor takes the same V1217_SITUATION frontier-head lock before
    recording invalidation. The start-gate and submission tables have unique
    order/authorization/tranche and client-order identities respectively.
    """

    def __init__(self, connection) -> None:
        self._connection = connection
        self._messages = DurableMessageStore(connection)
        self._state = OwnerStateStore(connection)
        self._specs = OrderSpecStore(connection)
        self._constructions = PositionConstructionStore(connection)
        self._authorizations = SubmitAuthorizationStore(connection)
        self._lineage = V1217OrderLineageStore(connection)
        self._holds = V1217HoldStore(connection)
        self._starts = LifecycleStartGateStore(connection)
        self._submissions = LifecycleSubmissionStore(connection)

    def admit(
        self, *, order_spec_id: str, start_gate_id: str,
        submission_intent_id: str,
    ) -> V1217Admission:
        spec_record = self._specs.get_by_order_spec_id(order_spec_id=order_spec_id)
        if spec_record is None:
            raise V1217AdmissionError("persisted Order Spec is absent")
        # All mutable v1.2.17 situation transitions must take this same lock.
        self._messages.lock_frontier_head(scope_key=f"V1217_SITUATION:{spec_record.set_result_id}")
        existing_start = self._starts.get_by_order_spec_id(order_spec_id=order_spec_id)
        if existing_start is not None:
            existing_submission = self._submissions.get_by_start_gate_id(start_gate_id=existing_start.start_gate_id)
            existing_lineage = self._state.get(
                owner="Lifecycle", state_type="V1217_ORDER_LINEAGE", state_id=order_spec_id,
            )
            existing_proof = self._state.get(
                owner="Lifecycle", state_type="V1217_ADMISSION_PROOF", state_id=order_spec_id,
            )
            if (
                existing_start.start_gate_id != start_gate_id
                or existing_start.order_spec_digest != spec_record.payload_digest
                or existing_submission is None
                or existing_lineage is None
                or existing_proof is None
                or existing_submission.submission_intent_id != submission_intent_id
                or existing_submission.order_spec_id != order_spec_id
                or existing_proof.payload["v1217_admission_proof"]["start_gate_id"] != start_gate_id
                or existing_proof.payload["v1217_admission_proof"]["submission_intent_id"] != submission_intent_id
            ):
                raise V1217AdmissionError("admitted order identity changed on retry")
            return V1217Admission(existing_start, existing_submission, False)
        spec = spec_record.payload
        construction = self._constructions.get_by_construction_result_id(
            construction_result_id=spec_record.construction_result_id,
        )
        authorization = self._authorizations.get_by_order_spec_id(order_spec_id=order_spec_id)
        if construction is None or authorization is None:
            raise V1217AdmissionError("construction or Portfolio hold is absent")
        if construction.order_spec_digest != spec_record.payload_digest:
            raise V1217AdmissionError("Order Spec differs from persisted construction")
        booking = self._state.get(
            owner="Portfolio", state_type="portfolio_current_booking",
            state_id=spec_record.construction_result_id,
        )
        if booking is None:
            raise V1217AdmissionError("Portfolio booking is absent")
        booked = booking.payload["portfolio_current_booking_workflow"]["booking"]
        if booked["status"] != "AUTHORIZED" or booked["authorization_id"] != authorization.authorization_id:
            raise V1217AdmissionError("Portfolio booking does not authorize this hold")
        if canonical_json_digest(booked["submit_authorized"]) != authorization.payload_digest:
            raise V1217AdmissionError("Portfolio booking and durable authorization differ")
        lineage, _ = self._lineage.record(
            construction_result=construction.payload,
            order_spec=spec,
            submit_authorized=authorization.payload,
        )
        body = lineage["v1217_order_lineage"]
        self._require_governed("SET", body["set_configuration"]["set_id"], body["set_configuration"]["set_version"], body["set_configuration"]["configuration_content_digest"])
        position = body["position_configuration"]
        self._require_governed("Position", position["id"], position["version"], position["content_digest"])
        portfolio = body["portfolio_configuration"]
        self._require_governed("Portfolio", portfolio["configuration_id"], portfolio["configuration_version"], portfolio["configuration_content_digest"])
        # Check at the last possible local boundary, with database time rather
        # than a caller-provided timestamp, before durable Lifecycle insertion.
        self._require_current_situation(spec_record.set_result_id, spec_record.decision_cycle_id)
        self._holds.consume(
            authorization_id=authorization.authorization_id,
            order_spec_id=order_spec_id,
        )
        start, inserted = self._starts.accept(
            start_gate_id=start_gate_id, order_spec=spec,
            submit_authorized=authorization.payload,
        )
        submission, submission_inserted = self._submissions.prepare(
            submission_intent_id=submission_intent_id, start_gate=start,
        )
        proof = {"v1217_admission_proof": {
            "methodology_version": "v1.2.17",
            "order_spec_id": order_spec_id,
            "set_result_id": spec_record.set_result_id,
            "decision_cycle_id": spec_record.decision_cycle_id,
            "authorization_id": authorization.authorization_id,
            "start_gate_id": start_gate_id,
            "submission_intent_id": submission_intent_id,
            "order_spec_digest": spec_record.payload_digest,
            "authorization_digest": authorization.payload_digest,
            "lineage_digest": canonical_json_digest(lineage),
        }}
        proof_record, _ = self._state.put_if_absent(
            owner="Lifecycle", state_type="V1217_ADMISSION_PROOF",
            state_id=order_spec_id, payload=proof,
        )
        if proof_record.payload_digest != canonical_json_digest(proof):
            raise V1217AdmissionError("admission proof changed under same order identity")
        return V1217Admission(start, submission, inserted and submission_inserted)

    def _require_current_situation(self, set_result_id: str, decision_cycle_id: str) -> None:
        record = self._state.get(owner="SET", state_type="SET_V1217_SITUATION", state_id=set_result_id)
        if record is None:
            raise V1217AdmissionError("persisted v5 situation is absent")
        if canonical_json_digest(record.payload) != record.payload_digest:
            raise V1217AdmissionError("persisted situation digest differs")
        handoff = validate_market_handoff_v5(record.payload["set_v1217_situation"]["handoff"])["market_handoff"]
        if handoff["decision_cycle_id"] != decision_cycle_id or handoff["set_result_id"] != set_result_id:
            raise V1217AdmissionError("situation identity differs from Order Spec")
        if self._state.get(owner="SET", state_type="SET_V1217_INVALIDATED", state_id=set_result_id) is not None:
            raise V1217AdmissionError("situation was invalidated")
        if self._state.get(owner="SET", state_type="SET_V1217_TERMINAL", state_id=set_result_id) is not None:
            raise V1217AdmissionError("situation is terminal")
        validity = self._state.get(
            owner="SET", state_type="SET_V1217_PRE_ADMISSION_VALIDITY", state_id=set_result_id,
        )
        if validity is None:
            raise V1217AdmissionError("current pre-admission Set observation is absent")
        if canonical_json_digest(validity.payload) != validity.payload_digest:
            raise V1217AdmissionError("pre-admission Set observation digest differs")
        validity_body = validity.payload["set_v1217_validity"]
        if (
            validity_body.get("status") != "VALID"
            or validity_body.get("set_result_id") != set_result_id
            or validity_body.get("decision_cycle_id") != decision_cycle_id
            or datetime.fromisoformat(validity_body["evaluated_at"].replace("Z", "+00:00"))
            < datetime.fromisoformat(handoff["snapshot"]["matched_at"].replace("Z", "+00:00"))
        ):
            raise V1217AdmissionError("pre-admission Set observation is invalid")
        with self._connection.cursor() as cursor:
            cursor.execute("SELECT clock_timestamp()")
            now = cursor.fetchone()[0]
        if now < datetime.fromisoformat(validity_body["evaluated_at"].replace("Z", "+00:00")):
            raise V1217AdmissionError("pre-admission observation is from the future")
        expiry = handoff["situation_validity"]["expires_at"]
        if expiry is not None and now >= datetime.fromisoformat(expiry.replace("Z", "+00:00")):
            raise V1217AdmissionError("situation expired before Lifecycle admission")

    def _require_governed(self, component: str, config_id: str, version: str, digest: str) -> None:
        # Row lock serializes a concurrent CAS revocation/repointing update.
        with self._connection.cursor() as cursor:
            cursor.execute(
                """SELECT payload_json::text, payload_digest FROM triggertrade_owner_state_records
                   WHERE owner = %s AND state_type = 'V1217_EFFECTIVE_CONFIGURATION'
                     AND state_id = %s FOR UPDATE""",
                (component, "current"),
            )
            row = cursor.fetchone()
        if row is None:
            raise V1217AdmissionError(f"{component} effective configuration authority is absent")
        import json
        payload = json.loads(str(row[0]))
        if canonical_json_digest(payload) != str(row[1]):
            raise V1217AdmissionError(f"{component} effective configuration record digest differs")
        current: dict[str, Any] = payload["v1217_effective_configuration"]
        if (
            current.get("status") != "AUTHORIZED"
            or current.get("configuration_id") != config_id
            or current.get("configuration_version") != version
            or current.get("configuration_content_digest") != digest
        ):
            raise V1217AdmissionError(f"{component} configuration is not currently authorized")
