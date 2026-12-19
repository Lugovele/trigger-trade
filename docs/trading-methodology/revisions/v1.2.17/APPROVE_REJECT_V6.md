# TriggerTrade — Approve / Reject v6 ownership amendment

**Flow:** Position Rules → Portfolio Rules. **Methodology:** v1.2.17. **Contract version:** 6, replacing v5 for newly implemented Position-owned Direction cycles. Documentation target only; strict schema/registry/runtime support is pending. The old v5 contract remains valid for historical/implemented cycles and must not be reinterpreted.

The existing two-stage P1 sequence and three variants remain: initial OPPORTUNITY_DECISION; post-grant CONSTRUCTION_RESULT(CONSTRUCTED or REJECT). This version changes only the initial side-decision ownership evidence and the resulting consistency requirement. Position pins its configuration and decides LONG/SHORT/NO TRADE before initial APPROVE/REJECT. Portfolio may grant only an APPROVE with a single Position-selected side. A NO TRADE result is an initial REJECT and carries no grant, plan, tranche, spec or approved economics.

## Normative initial-decision delta from v5

```yaml
position_decision:
  contract_version: 6
  event_variant: OPPORTUNITY_DECISION
  event_id: string
  occurred_at: RFC3339-timestamp
  position_decision_id: string
  decision_cycle_id: string
  set_result_id: string
  symbol: string
  decision: APPROVE | REJECT
  direction_decision: LONG | SHORT | NO_TRADE  # Position-owned; never Set recommendation
  direction_policy_id: nullable-string          # pinned Position policy identity when valid
  direction_policy_version: nullable-string
  direction_policy_content_digest: nullable-string
  reason_code: string
  opportunity_checks:
    configuration: PASS | FAIL | UNAVAILABLE
    direction_decision: PASS | FAIL | UNAVAILABLE
    market_context: PASS | FAIL | UNAVAILABLE
    price_geometry: PASS | FAIL | UNAVAILABLE
    minimum_rr: PASS | FAIL | UNAVAILABLE | NOT_APPLICABLE
  construction_gates: NOT_YET_EVALUATED
```

The old `opportunity_checks.set_direction` is **removed**; retaining it under another label as a check that the Position side equals a Set side is prohibited. The governed Position **configuration** identity/version/digest is still pinned before every emitted initial decision under P17. If no configuration can be pinned, fail closed without an initial wire decision. APPROVE requires `direction_decision` LONG/SHORT, a PASS direction gate and non-null direction-policy ID/version/digest. **Every initial REJECT requires `direction_decision: NO_TRADE`**, including a case where a candidate side was considered but geometry, evidence or another mandatory gate failed. The three direction-policy identity fields must be jointly non-null for a valid policy within the pinned configuration; they may be jointly null only for a REJECT caused by a missing or invalid policy *within a pinned configuration*, with an explicit reason code and `opportunity_checks.configuration` FAIL/UNAVAILABLE. Any raw/partial invalid policy identifiers and any considered side may be retained only as diagnostic evidence in Position-owned state; they are not final trade authority. A rejected side-specific geometry check does not authorize switching to the opposite side unless that side independently satisfies the pinned policy and original qualified Trigger facts. Exact policy evidence identities are retained in Position's durable decision record; if a wire-level digest or additional fields are required, the strict v6 schema must define them before implementation. Replayed identical decisions are idempotent; changed content under the same ID fails closed.

## Post-grant continuity

For CONSTRUCTION_RESULT, v5's capital/grant, rule-result, plan/tranche/spec, approved-economics and digest fields and timing remain substantively unchanged. The contract version becomes 6. A CONSTRUCTED `direction` is the **Position-selected** LONG/SHORT from that cycle's initial APPROVE and must match the final ORDER_SPEC direction and BUY/SELL mapping. A construction REJECT produces no successful spec or hold. Portfolio still books a hold only after successful construction and current capacity gates, then emits Submit Authorized; it never selects or reverses direction. Order Spec v5 remains shape-compatible because its final required direction already exists; its producer authority changes, not its value type.

The active v5 wire schema, `APPROVE_REJECT.md`, `PORTFOLIO_RULES.md` initial check and current code describe historical/implemented behavior. They do not validate a v6 message. A versioned strict v6 schema, registry and producer/consumer migration are required before use. No new business edge, funding formula, capital limit or execution rule is created here.
