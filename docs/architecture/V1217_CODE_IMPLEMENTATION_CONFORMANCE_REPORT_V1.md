# v1.2.17 code implementation conformance report V1

> **WITHDRAWN.** Superseded by [methodology revision v1.2.18](../trading-methodology/revisions/v1.2.18/README.md). Kept as history.

**Current status (2026-10-29): PARTIAL ATOMIC ADMISSION / PARTIAL INFRASTRUCTURE — not activated.** Sections 1–17 preserve the original partial-implementation checkpoint. Section 18 records the infrastructure continuation. Section 19 records the atomic-admission continuation. No historical replay, backtest, training, production deployment, commit or push was performed.

## 1. Executive implementation status

A side-free, synthetic v1.2.17 decision path is implemented and tested. It is opt-in and does not replace the active v4/v5 Set and Position workflows. A production direction policy, versioned Set configuration, strict published v5/v6 wire schemas, durable configuration pin and situation monitor, and Lifecycle integration are absent. Accordingly, v1.2.17 is **not** executable end to end in the live or historical runner. The old path remains the only active path.

## 2. Authority and identities

The governing amendment is `docs/trading-methodology/revisions/v1.2.17/README.md`, with `SET_AND_COMPONENTS.md`, `MARKET_HANDOFF_V5.md`, `POSITION_RULES.md`, and `APPROVE_REJECT_V6.md` in the same directory. The migration inventory is `docs/architecture/POSITION_OWNED_TRADE_DECISION_MIGRATION_PLAN_V1.md`. The v1.2.17 amendment supersedes conflicting v1.2.15/v1.2.16 side ownership, while retaining unchanged formulas and business edges. Historical MARKET_HANDOFF v4, APPROVE_REJECT v5, and J3–J7 remain distinct.

## 3. Pre-change requirement-to-code gap matrix

| ID | Binding requirement and source | Pre-change implementation/status | Correction needed; affected area and risk |
|---|---|---|---|
| R1 | Side-free situation, `MARKET_HANDOFF_V5.md` §§1–2 | v4 mandatory side; **NONCOMPLIANT** for v1.2.17 | Add v5 envelope/validator; contract interpretation risk. |
| R2 | Strict versioned v5 schema, same §2 and §6 | Only v4 published schema; **NOT IMPLEMENTED** | Publish schema and generate validator/registry artifact; wire-compatibility risk. |
| R3 | Set qualifies situation without final side, `SET_AND_COMPONENTS.md` | Active Set v4 side binding; **NONCOMPLIANT** | New versioned Set configuration/resolver; strategy-definition risk. |
| R4 | Stable side-independent situation identity and causal evidence, v5 §§1–3 | No v5 identity/evidence; **NOT IMPLEMENTED** | Content-bound IDs, validation; replay-integrity risk. |
| R5 | Durable Set validity/invalidation and cancellation lineage, v5 §5 | v4 monitor only; **NOT IMPLEMENTED** | Versioned durable condition/monitor; stale-order risk. |
| R6 | Position-owned side or NO TRADE from pinned policy, `POSITION_RULES.md` §§1–2 | Old Position consumes v4 side; **NONCOMPLIANT** | New policy interface and pinned configuration; trade-side risk. |
| R7 | Position consumes thesis contexts and preserves formulas, `POSITION_RULES.md` §1, v5 §4 | Generic formulas largely ignore contexts; **PARTIALLY COMPLIANT** | Bind reference roles without changing formulas; price-geometry risk. |
| R8 | v6 initial decision and NO TRADE, `APPROVE_REJECT_V6.md` | v5 `set_direction` gate; **NONCOMPLIANT** | New versioned decision/validation; grant-eligibility risk. |
| R9 | v6 construction binds side through spec, v6 post-grant clause | v5-only construction; **PARTIALLY COMPLIANT** | Versioned confirmation and side check; wrong-side order risk. |
| R10 | Portfolio grants only eligible v6 approvals, v6 post-grant clause | v5-only grant acceptance; **NONCOMPLIANT** | Version routing, NO TRADE rejection; capital-authority risk. |
| R11 | Order Lifecycle and cancel lineage, `SET_AND_COMPONENTS.md` and v5 §5 | v4/v5 active lifecycle only; **NOT IMPLEMENTED** for v5/v6 | Durable v1.2.17 lineage and stale/duplicate prevention; execution risk. |
| R12 | Future research invokes canonical Position, migration plan | J3–J7 research constructor is independent; **NOT IMPLEMENTED** for future v1.2.17 | Versioned orchestration, not a new job; research-identity risk. |

The pre-change map contains **12 gaps**: five NONCOMPLIANT, two PARTIALLY COMPLIANT, and five NOT IMPLEMENTED. Existing v4/v5 behavior is compliant with its historical contracts; the statuses above concern the new v1.2.17 path.

## 4. Files changed in this task

Added `src/triggertrade/contracts/v1217.py`, `src/triggertrade/set_engine/situation_v1217.py`, `src/triggertrade/position_rules/v1217.py`, `src/triggertrade/research_v2_canonical_v1217.py`, `tests/unit/test_v1217_situation_position.py`, and this report. Modified `src/triggertrade/position_rules/handler.py`, `src/triggertrade/position_rules/formulas.py`, `src/triggertrade/position_rules/construction.py`, `src/triggertrade/portfolio_grants.py`, and `src/triggertrade/capital_grants.py`. The shared registry, published binding graph and contract tests remain unchanged, so they continue to advertise only historical active versions. Pre-existing unrelated working-tree changes were preserved.

## 5. Corrections implemented

`contracts/v1217.py:70` validates a detached v5 envelope with no side, qualified occurrences, metric/level references, provenance, timestamps, context bindings and validity identity. `set_engine/situation_v1217.py:47` builds a deterministic side-independent matched situation from already qualified events; nonmatch emits no handoff. `position_rules/v1217.py:95` makes the pure initial Position decision from an explicit policy identity matched to Position configuration metadata, or returns NO TRADE. It reuses existing Entry, SL, TP, geometry and gross R:R functions; `:239` reuses canonical construction for post-grant sizing and economics. `contracts/v1217.py:231` validates v6 initial and `:276` validates post-grant continuity. `portfolio_grants.py:266` and `capital_grants.py:76` accept eligible v6 decisions only through explicit `allow_v1217=True` pure calls; the shared defaults reject them. `position_rules/construction.py:233` blocks a v6 decision/evaluation side mismatch before construction and defaults to rejecting v6. `position_rules/handler.py:58` and `position_rules/formulas.py:590` explicitly confine the legacy evaluator to v4 handoffs. `research_v2_canonical_v1217.py:41` is a pure composition only; no runner invokes it.

## 6. MARKET_HANDOFF v5 status

**IMPLEMENTED AND TESTED:** a strict Python shape/semantic validator and opt-in pure Set producer. It rejects a hidden snapshot side, future observations, contradictory relative levels, duplicate/unknown identities and invalid context references. IDs cover supplied decision-driving content; the pure producer requires a frozen match-time `created_at`. **NOT IMPLEMENTED:** a published versioned JSON wire schema, generated schema artifact, durable same-ID conflict check, active versioned Set configuration, authenticated source-publication proof and complete frozen condition persistence. This is not an operational v5 producer.

## 7. Position Rules status

**IMPLEMENTED AND TESTED:** explicit policy decision interface, fail-closed absence/identity mismatch, qualified-condition support check, NO TRADE, causal expiry check, compatible price formulas, REQUIRED reference-use check, configuration/evidence continuity before construction. **BLOCKED:** no owner-defined production direction policy or governed policy registry, no durable Position configuration pin, and no versioned Set export that proves a policy's side-specific qualified setup. The test-only policy is not a production/default strategy. The current binding verifies declared policy ID/version/digest against configuration metadata; it does not authenticate arbitrary policy code. Therefore no active trade decision may rely on this pure path.

## 8. APPROVE_REJECT v6 status

**IMPLEMENTED AND TESTED in Python:** v6 initial APPROVE/REJECT with Position side or NO TRADE, no `set_direction` field, jointly valid policy identity, gate requirements, and v6 construction shape/cross-message side check. Shared construction rejects evaluation/decision side conflict. **NOT IMPLEMENTED:** published strict v6 wire schema, durable v6 decision record/pin and outbox/replay conflict handling. The post-grant validator reuses the unchanged v5 construction shape on a local validation copy; it does not reinterpret incoming v5 traffic.

## 9. Portfolio Rules integration

**IMPLEMENTED AND TESTED in explicitly opted-in pure evaluation:** v6 APPROVE can enter existing grant logic; NO TRADE cannot receive a grant. Shared default entry points reject v6. Capital availability, constraints and allocation formulas were not changed. **NOT TESTED/NOT IMPLEMENTED for v1.2.17:** durable grant/hold/authorization workflow on v6 outbox events and restart recovery.

## 10. Order Lifecycle integration

**PARTIAL:** the pure construction result uses the unchanged Order Spec v5 builder, binds final direction to Position's initial approval, and reuses existing sizing/economics. The active Lifecycle remains on the historical path. No v1.2.17 durable situation-to-order/cancellation integration, stale-handoff admission guard, or restart/duplicate-order proof exists. No exchange behavior was modified.

## 11. Research infrastructure compatibility

`research_v2_canonical_v1217.py` composes side-free Set, Position, Portfolio and construction pure functions in the canonical ordering, explicitly opting into v6 pure grant/construction checks. It has no replay, fill simulation or accounting code, and does not change J3–J7. It is a **synthetic integration seam**, not a production or historical runner: it lacks durable pin/outbox/replay protection and cannot make an owner-approved production policy available.

## 12. Focused verification

Synthetic test command: `python -m pytest -q -o addopts= tests/unit/test_v1217_situation_position.py tests/contract/test_contract_binding_layer.py tests/contract/test_b0_v1_2_16_contract_alignment.py tests/unit/test_capital_grants.py tests/unit/test_portfolio_grants_b8b.py tests/unit/test_position_construction_b7b.py tests/unit/test_position_opportunity_b7a.py tests/unit/test_research_v2_set_contract.py`. Final result: **143 passed, 11 skipped, 0 failed**. Compilation of the four new Python modules passed and `git diff --check` found no whitespace errors. The synthetic tests cover side-free v5, deterministic identities, LONG/SHORT and NO TRADE with a test-only policy, malformed handoffs, v6 semantics, grant/construction, pure research composition, and policy-callback isolation. They do **not** prove durable monitoring, active runner conformance or Lifecycle integration.

## 13. Historical regression assessment

The v4 Set handler, v4 Position evaluator, v5 decision contract, J3–J7 definitions, historical manifests, source data and financial artifacts were not migrated. The shared registry/binding graph still accepts only historical v4/v5 on those edges; the legacy Position handler and direct formula entry point reject v5. Existing financial formulas are reused. No prior financial result is retroactively described as v1.2.17. This is a scoped code/test assessment, not a replay-based equivalence proof.

## 14. Post-change requirement compliance matrix

| ID | Updated implementation/test evidence | Status |
|---|---|---|
| R1 | `contracts/v1217.py:70`; side-free synthetic test | PASS for pure envelope |
| R2 | No published v5 strict schema/generated artifact | FAIL |
| R3 | `set_engine/situation_v1217.py:47`, but no active Set config/handler | NOT VERIFIED for active path |
| R4 | Content-bound pure IDs/causal validator; synthetic repeatability tests | PASS for pure path |
| R5 | No v5 durable monitor/condition store | FAIL |
| R6 | `position_rules/v1217.py:95`; test-only LONG/SHORT/NO TRADE; no production policy/pin | NOT VERIFIED for active path |
| R7 | Existing formula reuse and bound-reference checks; no full family migration | NOT VERIFIED for all Set families |
| R8 | `contracts/v1217.py:231`; v6 focused tests | PASS for pure envelope |
| R9 | `position_rules/v1217.py:239`, `construction.py:233`; synthetic order test | PASS for pure construction |
| R10 | `portfolio_grants.py:266`, `capital_grants.py:76`; synthetic grant/no-grant tests | PASS for pure evaluation |
| R11 | No v1.2.17 durable Lifecycle path | FAIL |
| R12 | `research_v2_canonical_v1217.py:41`; synthetic composition only | NOT VERIFIED as runnable research |

Five requirements have pure-path PASS evidence; four remain NOT VERIFIED for active use; three FAIL. A pure-path PASS does not imply complete canonical application conformance.

## 15. Independent review findings

Architecture and change reviewers identified policy/config pinning, REQUIRED/PREFERRED thesis handling, content identity, mutable handoff evidence and legacy v5 routing risks. These prompted code changes and focused regression checks. Security review identified v6 side mismatch in shared construction, incomplete Set identity and mutable policy input; these were corrected. Final architecture review: `ARCHITECTURE_APPROVED` for the **inactive pure scaffold** only. Final trading-rules review: `TRADING_RULES_APPROVED`. Final security change review: `SECURITY_CHANGE_APPROVED`. Final change review: `APPROVED_FOR_COMMIT` for the **scoped partial deliverable**, explicitly not active-runtime conformance. The user prohibited commit and push, so the review gate is not followed by Git publication.

## 16. Remaining blockers and limitations

The smallest missing owner trading decision is the **first explicit Position direction policy and its configuration**, including which qualified Set facts support each side and conflict handling. This task cannot invent it. The test policy can return either side from the same opaque synthetic condition ID; that proves the interface only, not genuine side-supported J3–J7 setups. Separately, engineering work remains for strict published v5/v6 schemas/registry, complete origin provenance validation against versioned Set definitions, durable Set/Position/Portfolio records, situation invalidation/cancellation and Lifecycle authorization, plus active research orchestration. Current pure validators cannot authenticate a caller's market-source evidence by themselves. These are material gaps, so the implementation is partial.

## 17. Exact next action

Specify and version the first production Set evidence export and Position direction policy, then implement their durable v5/v6 workflow with strict schemas and focused restart/cancellation tests before any v1.2.17 trading or historical execution. Preserve the old J3–J7 path and identities throughout.

## 18. Infrastructure continuation — 2026-10-29

### Scope and original gap register

This continuation keeps the original **12-gap** register in §3 and the previous pure-path results in §§5–15. It does not reinterpret the earlier 143-pass/11-skip checkpoint as a result of this continuation. The current readiness classification is **PARTIAL_INFRASTRUCTURE**. An unconfigured future trading policy is a separate policy dependency; it is not counted as an infrastructure defect. The new path remains opt-in and inactive.

| Gap | Current strategy-independent implementation and verification | Status |
|---|---|---|
| R1 side-free handoff | `contracts/v1217.py` and `set_engine/situation_v1217.py`; synthetic side-free tests | PASS for versioned producer/validator |
| R2 strict v5/v6 wire contract | `_v1217_wire_schema.py`, published `schemas/v1.2.17/wire.schema.json` and explicit-only `CONTRACT_REGISTRY.json`; round-trip and invalid-input tests | PASS for strict standalone contract; old active registry unchanged |
| R3 Set qualification | Pure resolver and `SetV1217Store.resolve_and_record` persist supplied qualified facts and frozen condition | NOT VERIFIED against a governed v1.2.17 Set configuration; no such configuration is introduced here |
| R4 deterministic identity/causality | v5 semantic validator plus durable formation binding and same-ID conflict; synthetic tests | PASS for supplied evidence; external source publication is not authenticated by this store |
| R5 situation lifecycle | `SetV1217Store` persists situation/condition/outbox; `SetV1217Monitor` delegates frozen-predicate cancellation to F-013 and records sticky invalidation after a signal | FAIL as complete lifecycle: no active dispatch, pre-placement invalidation/admission race and expiry-driven cancellation unresolved |
| R6 Position-owned decision and pin | `PositionV1217Store` pins supplied rules before decision and emits v6; explicit policy or NO TRADE; no Set side | PARTIAL: effective governed configuration and persisted Set producer identity are not verified by this store |
| R7 Entry/SL/TP thesis/formulas | Existing formula path reused; REQUIRED binding remains strict, PREFERRED eligibility fallback and fixed SL/TP independence were corrected after trading-rules review | NOT VERIFIED for all future Set families; no formula or strategy conversion claimed |
| R8 v6 initial / NO TRADE | Strict schema and semantic validator; malformed extra-field regression; no Order Spec from NO TRADE | PASS in opt-in contract and pure path |
| R9 v6 construction | Opt-in Position construction workflow, persisted Position decision/pin continuity, v6 result and Order Spec validation | PASS for bounded workflow; database transaction tests skipped |
| R10 Portfolio grant | Opt-in durable grant, booking and authorization stores with Portfolio policy identity/digest; NO TRADE excluded | PARTIAL: no active dispatcher or complete persisted admission gate |
| R11 Lifecycle/cancellation lineage | `V1217OrderLineageStore` records Set→Position→grant→construction→Order Spec→authorization identities; F-013 cancellation behavior reused in synthetic tests | FAIL as admission: lineage store has no active caller and does not atomically check current Set validity, expiry, hold and persisted authorization at order start |
| R12 future research seam | Existing pure `research_v2_canonical_v1217.py` remains; historical J3–J7 unchanged | NOT VERIFIED as a durable research orchestration path; no new job or replay added |

The continuation **fully closes R2 at the standalone strict-contract level**, advances R4/R5/R6/R9/R10/R11 with durable opt-in components, and preserves the five prior pure-path corrections. It does **not** close the active-path lifecycle and admission gaps. No finding is marked PASS solely because an uncalled store or schema exists.

### Corrections and exact touched files

New files: `src/triggertrade/contracts/_v1217_wire_schema.py`, `docs/trading-methodology/schemas/v1.2.17/wire.schema.json`, `docs/trading-methodology/schemas/v1.2.17/CONTRACT_REGISTRY.json`, `src/triggertrade/persistence/set_v1217_store.py`, `set_v1217_monitor.py`, `position_v1217_store.py`, `v1217_order_lineage.py`, `tests/contract/test_v1217_schema.py`, and `tests/unit/test_v1217_durable_boundaries.py` (the four persistence basenames are under `src/triggertrade/persistence/`). Updated existing code: `src/triggertrade/contracts/schema_validator.py`, `contracts/v1217.py`, `position_rules/v1217.py`, `position_config_pins.py`, `position_construction.py`, `order_specs.py`, `submit_authorizations.py`, `portfolio_current_booking.py`, and these persistence files: `position_config_pin_store.py`, `capital_grant_store.py`, `portfolio_grant_decision_store.py`, `position_construction_store.py`, `position_construction_workflow.py`, `order_spec_store.py`, `submit_authorization_store.py`, `portfolio_current_booking_workflow.py`. Updated tests: `tests/unit/test_v1217_situation_position.py`. This report is updated. Earlier v1.2.17 files are listed as updated, not newly created in this continuation.

The versioned schema is an **executable artifact** newly implemented after the frozen documentation said it did not yet exist. Its presence does not edit the approved methodology text or activate the old registry. Default legacy call paths still reject v6 unless `allow_v1217=True`; v4/v5 wire identities and old J3–J7 jobs remain untouched. No historical artifact was modified or reclassified.

### Configuration, lifecycle and integration limits

Set formation binding prevents a changed configuration or matched identity within one formation epoch; Position config is durably pinned before evaluation, and Portfolio grant records a supplied policy identity and content digest. These are content/identity controls, **not proof that caller-supplied versions are the effective governed versions**. The Position durable store validates its supplied v5 payload but does not fetch and authenticate the persisted Set producer record. Source-publication/completed-candle authenticity remains the responsibility of a future governed producer.

F-013 supplies frozen-condition monitoring, duplicate cancellation handling and terminal tombstones for a *bound pending order*. The v1.2.17 wrapper verifies situation lineage and records sticky invalidation after an F-013 signal. It does not yet provide a complete creation→active→expired→terminal state machine for v5. In particular, pre-placement invalidation and expiry must be serialized against order admission, and expiry must use a configured frozen predicate rather than an invented rule. No active dispatcher invokes the wrapper. The auxiliary lineage record does not constitute submission authority. Current booking can authorize v6 without an atomic current-situation gate; therefore it must not be used for production submission.

The pure synthetic composition still demonstrates valid situation→Position LONG/SHORT/NO TRADE→Portfolio grant/reject→post-grant size/Order Spec. Opt-in durable stores cover several edges, but the complete live workflow has no active versioned router and no atomic Set-validity/Portfolio-hold/Lifecycle admission transaction. No production policy, Set configuration, research job, or default activation was introduced. Current support-ID membership proves only that a cited Trigger condition qualified; it does **not** prove that condition supports the policy-selected side. A future explicit policy and governed configuration must establish that relation; old directional setups cannot be relabelled as side-neutral without a strategy decision.

### Focused verification and independent review

The continuation's final bounded command covering v1.2.17 contracts, pure and durable synthetic tests, pins, construction, grants, booking, authorization and F-013 cancellation returned **106 passed, 34 skipped, 0 failed**. All 34 skipped tests require `TRIGGERTRADE_POSTGRES_DSN` (2 pin-store, 6 construction, 2 construction-store, 3 grant, 4 booking, 3 authorization-store, 14 F-013). No PostgreSQL-backed atomicity/restart/concurrency claim is made. Python compilation of new modules passed, and `git diff --check` reported no whitespace errors. Security review found an unreachable strict v6 initial schema check; it was moved into the validator and malformed-payload regression passed. Trading-rules review found that PREFERRED fallback and FIXED SL/TP handling had drifted; both were corrected. PREFERRED fallback is limited to preselection ineligibility and cannot override rounding or other terminal failures. Focused tests passed. Reviewer findings on atomic admission, effective config governance and persisted producer identity remain open and are reflected above. **Independent review does not approve activation.**

### Exact next action

Complete and test an opt-in, atomic v1.2.17 admission workflow that authenticates persisted Set, Position, Portfolio, construction, hold and authorization records, serializes current invalidation/expiry with Lifecycle start, and wires governed observation/placement/terminal events into F-013. Verify transaction, replay and race behavior with PostgreSQL synthetic fixtures before considering infrastructure ready. Defining the first trading policy and Set configuration is a later, separate task.

## 19. Atomic-admission continuation — 2026-10-29

**Pre-task status:** §18 reported `PARTIAL_INFRASTRUCTURE`, with no atomic admission operation, no Portfolio hold state for v1.2.17, no effective-version authority, and no PostgreSQL verification. The following changes are opt-in infrastructure; no Set or Position policy/configuration was added.

### Operation and transaction boundary

`persistence/v1217_atomic_admission.py:admit_v1217_order` is the new canonical opt-in entry point. It opens one `PostgresUnitOfWork` and calls `V1217AtomicAdmissionStore.admit`. The operation resolves a persisted Order Spec, takes the `V1217_SITUATION:{set_result_id}` PostgreSQL frontier-head row lock, checks an existing start gate/submission/admission proof on retry, validates the persisted construction and Submit Authorized/booking record, invokes the existing v1.2.17 lineage validator against persisted Set/Position/Portfolio records, checks three locked effective-configuration rows, checks the Set pre-admission validity frontier, sticky invalidation and expiry against database time, consumes the Portfolio hold, then writes the existing unique Lifecycle start gate, submission intent and immutable `V1217_ADMISSION_PROOF`. The caller receives no exchange authority or API call. A raised exception rolls back all newly written lineage/hold/start/submission/proof effects through the unit of work. Unique constraints on the existing Lifecycle tables limit duplicate order, authorization, tranche and client-order identities. The same situation lock is taken by `SetV1217Monitor.evaluate_pending` before it records invalidation. A retry of an already admitted identical order joins its durable start/submission record and does not create another intent.

`persistence/v1217_hold_store.py:V1217HoldStore` adds a v1.2.17-only ACTIVE/REVOKED/CONSUMED hold record in the existing owner-state table. The opt-in Portfolio booking workflow creates it in the same caller transaction as Submit Authorized; admission locks and consumes it with compare-and-set. A revoked, expired, missing or differently consumed hold fails closed. No new hold lifetime is invented: the normal booking creates a null expiry because the canonical booking contract supplies none. The effective-configuration check reads one `V1217_EFFECTIVE_CONFIGURATION/current` owner-state row per component `SET`, `Position`, `Portfolio`, takes `FOR UPDATE`, checks the stored digest and exact identity/version/content digest, and requires `AUTHORIZED`. This task does **not** install a governed publisher for these rows or declare old SQLite/research pointers authoritative. Therefore normal admission currently fails closed unless a separately governed source creates the exact records.

`SetV1217Monitor.evaluate_pending` now evaluates the existing F-013 frozen predicates when governed observations arrive before placement. It writes a sticky `SET_V1217_INVALIDATED` record for proven invalidation/unavailability or a mutable VALID pre-admission frontier; it does not emit a cancellation signal for an unbound order. Matching terminal events write a sticky `SET_V1217_TERMINAL` marker before F-013 returns STOPPED and cannot publish a new VALID frontier. Admission requires a VALID frontier and rejects invalidation or terminal state. This preserves F-013's delayed-placement cancellation behavior after an order exists. There is still no active market-observation dispatcher feeding the v1.2.17 monitor, and no canonical freshness interval is specified for a last VALID observation.

`LifecycleSubmissionStore.mark_submitting` now rejects a v1.2.17 Position/lineage by default. Explicit `allow_v1217=True` requires both records plus the atomic admission proof, a matching consumed hold, the three still-authorized effective configurations, and current Set validity under the same situation lock before persisting a dispatch cutpoint. Legacy calls keep their old default. This cutpoint check is not an atomic exchange submission: Set invalidation may still arrive between the committed cutpoint and the external API call. The established target-client-order identity and uncertain/reconcile semantics remain, but no v1.2.17 dispatcher is activated here.

### Post-change predicate matrix

| Predicate | Code evidence | Status |
|---|---|---|
| v5 situation / v6 Position and construction / Order Spec contract identity | Persisted records plus `V1217OrderLineageStore.record`, strict v5/v6 and Order Spec validators | IMPLEMENTED; PostgreSQL path NOT VERIFIED |
| Current invalidation/expiry/terminal | Shared situation row lock, pre-placement frozen-predicate evaluation/VALID frontier or sticky invalidation, terminal marker, database `clock_timestamp()` before Lifecycle insertion, explicit dispatch-cutpoint recheck | PARTIALLY VERIFIED synthetically; active observation/terminal dispatch is absent and PostgreSQL races untested |
| Effective Set/Position/Portfolio versions | Locked exact `V1217_EFFECTIVE_CONFIGURATION/current` rows; absent/mismatch fails closed | IMPLEMENTED reader; governance publisher/authority BLOCKED |
| Portfolio hold | Opt-in booking creates durable hold; locked consume/revoke/expiry checks | IMPLEMENTED; PostgreSQL race and capacity tests NOT VERIFIED |
| Idempotent Lifecycle intent | Existing unique start-gate/submission stores, same-identity retry join | IMPLEMENTED; concurrent PostgreSQL behavior NOT VERIFIED |
| External dispatch/cancel | Explicit v1.2.17 cutpoint checks admission proof, consumed hold, effective configurations and current situation; F-013 cancellation mechanics preserved | PARTIAL: no active dispatcher; post-cutpoint/pre-exchange race remains |

### Test database and verification

No existing DSN was used. `TRIGGERTRADE_POSTGRES_DSN` and `TRIGGERTRADE_V1217_TEST_DSN` were absent. Docker CLI was installed, but neither Docker Desktop Linux nor the default local engine became available after a hidden start request. No migration ran against any database. The new integration fixture requires a local `triggertrade_v1217_test` database on port 55432, rejects libpq hostaddr/service indirection, and creates/drops only its unique test schema. It was collected but skipped. The final bounded suite, including the adjacent pure Lifecycle submission test, returned **117 passed, 44 skipped, 0 failed**. Three new PostgreSQL integration tests were among the skips; the remaining 41 skips were existing database-dependent tests. These skips cannot verify row-lock ordering, rollback, concurrent admission/revocation, restart or SQL compatibility. Compilation and scoped `git diff --check` passed.

To prepare a dedicated local test database in Windows PowerShell 5.1 after Docker Desktop is running, use a separate shell and ephemeral container (test credentials only; no existing volume is mounted):

```powershell
$testPassword = [guid]::NewGuid().ToString('N')
docker run --rm -d --name triggertrade-v1217-test -e POSTGRES_DB=triggertrade_v1217_test -e POSTGRES_USER=tt_v1217_test -e POSTGRES_PASSWORD=$testPassword -p 127.0.0.1:55432:5432 postgres:16-alpine
$env:TRIGGERTRADE_V1217_TEST_DSN = "postgresql://tt_v1217_test:${testPassword}@127.0.0.1:55432/triggertrade_v1217_test"
$env:TRIGGERTRADE_POSTGRES_DSN = $env:TRIGGERTRADE_V1217_TEST_DSN
python -m pytest -q -o addopts= tests/integration/test_v1217_atomic_admission_pg.py tests/unit/test_position_config_pin_store.py tests/unit/test_position_construction_b7b.py tests/unit/test_portfolio_grants_b8b.py tests/unit/test_portfolio_current_booking_b8c.py tests/unit/test_submit_authorization_store.py tests/unit/test_set_cancellation_b6.py tests/unit/test_lifecycle_submission_store.py
```

The command starts no TriggerTrade runtime, exchange adapter, replay or historical job. Stop only that named disposable container when finished; do not run broad Docker cleanup.

### Files and remaining technical action

Added `src/triggertrade/persistence/v1217_atomic_admission.py`, `src/triggertrade/persistence/v1217_hold_store.py`, `tests/unit/test_v1217_atomic_admission.py`, and `tests/integration/test_v1217_atomic_admission_pg.py`. Updated `src/triggertrade/persistence/portfolio_current_booking_workflow.py`, `src/triggertrade/persistence/lifecycle_submission_store.py`, `src/triggertrade/persistence/set_v1217_monitor.py`, `tests/unit/test_v1217_durable_boundaries.py`, and this report. Historical contracts, J3–J7 code, financial reports and artifacts remain unchanged.

**Verdict: PARTIAL_ATOMIC_ADMISSION; overall PARTIAL_INFRASTRUCTURE.** The next technical action is to establish the canonical PostgreSQL effective-configuration authority and its transactional publisher, run the dedicated PostgreSQL suite including deterministic admission/invalidation and hold-revocation races, then connect governed observations and the v1.2.17 dispatcher while closing the post-cutpoint/pre-exchange cancellation race. No production activation is justified by this checkpoint.

**Independent review:** architecture review approved the scoped terminal/admission remediation; trading-rules review approved pre-placement frozen-predicate handling and found no formula or threshold changes; security change review approved admission-proof/dispatch rechecks and the dedicated test-DSN guard. Final change review returned `APPROVED_FOR_COMMIT` for the **inactive partial deliverable only** after the 117-pass/44-skip suite. The user prohibited commit and push, so neither occurred. None of these approvals turns skipped PostgreSQL tests into evidence of transaction correctness or authorizes production activation.

## 20. Pre-commit review findings — 2026-12-18

**Scope:** landing this unit inactive. This section supersedes the review conclusions in §19 where they differ. It does not authorize activation.

**Corrected legacy regression (A-1 / TR-01).** Up to this point the unit changed `provenance.set_version` in every v4-sourced Order Spec from `set_result_id` to `set_provenance.set_version`, including with `allow_v1217=False`. Prices, quantity and decisions were unaffected, but the Order Spec and construction digests changed. Earlier statements here that legacy behavior was untouched were therefore inaccurate. `position_rules/construction.py` now uses `set_provenance.set_version` only for MARKET_HANDOFF v5 and keeps the previous value for legacy handoffs. `test_b7b_legacy_order_spec_provenance_and_digest_are_stable` pins the legacy value and digest.

`ORDER_SPEC.md` defines `provenance.set_version` as the frozen Set configuration version, so the legacy value is itself a known mismatch. Correcting it changes historical digests and needs a separate, versioned change.

### Activation blockers

None is newly reachable through this unit while it is inactive. TR-03 and TR-04 already exist in the legacy path and need a separate, versioned decision. All must be closed or explicitly resolved before any runtime passes `allow_v1217=True` or writes v1.2.17 records to a database served by the trading worker.

| ID | Severity | Blocker |
|---|---|---|
| A-2 / SEC-001 | HIGH | `services/owner_dispatch.py` accepts v1.2.17-derived Order Spec and Submit Authorized messages into a start gate without atomic admission. Worker-first strands the order; admission-first with a different gate ID raises a conflict the worker does not catch. |
| TR-02 | HIGH | PREFERRED take-profit fallback removes a TOO_FAR level from the pool and can approve a lower-priority target that default traversal must reject. |
| TR-03 | HIGH | Shared level helpers admit a wrong structural type by price side and do not implement family priority. Pre-existing in the legacy path; v5 exports unpruned levels and exposes it. |
| SEC-002 | MEDIUM | The booking risk policy identity, digest and caps are not bound to the authorized Portfolio configuration. |
| SEC-003 | MEDIUM | An evaluation with no observations leaves an earlier VALID record in force, and no freshness limit is defined. |
| TR-04 | MEDIUM | `available_at` is compared as text, so mixed timestamp precision or offset can drop levels or select the wrong entry price. Pre-existing shared helper. |
| A-3 | MEDIUM | Replay of an already persisted dispatch cutpoint raises once currentness has lapsed instead of returning the existing record. |
| A-4 | MEDIUM | Effective configuration is keyed by `current` per component, so only one Set can be authorized at a time. |
| SEC-004 | LOW | `mark_submitting` recognizes v1.2.17 by side records, not by the persisted construction contract version. |
| A-5 | LOW | Opt-in booking creates a v1.2.17 hold for a v5 construction. |
| TR-05 | LOW | Position approval is inferred from a reason string the policy can supply, and policy result field types are not validated. |
| TR-06 | LOW | The v5 ATR pattern does not enforce canonical Q18 text. |
| TR-07 | LOW | Price and risk failures share one generic wire reason. |

Documentation follow-up (A-6 / TR-08): the v1.2.17 methodology texts still say that no v5/v6 schema, registry or validator exists. Inactive, explicit-only versions now exist under `schemas/v1.2.17/`; no runtime conformance is claimed.

PostgreSQL locking, rollback, race and restart behavior remains unverified.
