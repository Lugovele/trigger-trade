# TriggerTrade — Market Handoff v5 (normative documentation contract)

**Flow:** Set → Position Rules.

**Methodology:** v1.2.17.

**Contract version:** 5, successor to historical/implemented MARKET_HANDOFF v4.
**Implementation status:** documentation target; no v5 wire schema, registry entry, validator or producer exists yet. The old v4 schema must not be used to validate a v5 message.

## 1. Meaning and invariants

One v5 handoff represents **one matched configured market situation**, never an instruction to open LONG or SHORT. It is emitted only after authoritative Trigger qualification and all required data/reference validation at the frozen cutoff. Its situation IDs are independent of any later Position side. A Set nonmatch or unavailable required market evidence emits no valid handoff. Position may produce LONG, SHORT or NO TRADE; the handoff does not prescribe one.

No field in the handoff may carry a preselected *trade* side, including under a “recommended”, “provisional”, “preferred”, “default”, “fixed”, “branch direction” or equivalent alias. Directional *market facts* remain expressible as signed Metric values, observed price/level relationships and qualified Trigger predicate identities. For example, `close > upper_breakout_level` is an observed condition if the configured Trigger actually qualified; it is not a LONG order. A Position rule may choose a side only if its versioned policy finds a qualified, side-supported setup and valid geometry. It must not manufacture the opposite branch or infer a missing Trigger occurrence.

## 2. Minimal conceptual payload

The following is the **normative field-level contract for implementation design**, not an executable schema. It reuses v4 identity, snapshot, instrument, volatility, levels and context concepts. Exact strict JSON shape/requiredness, canonical decimal/time normalization and content-digest algorithm must be codified in a versioned v5 schema before runtime emission. Fields shown as nullable are present but may be null only under the stated policy. No old v4 wire bytes are reinterpreted as v5.

```yaml
market_handoff:
  contract_version: 5
  decision_cycle_id: string                 # required; Set situation-cycle identity
  set_result_id: string                     # required; concrete matched result
  symbol: string                            # required
  created_at: RFC3339-timestamp             # required
  set_provenance:                           # required; v4 identity preserved
    set_id: string
    set_version: string
    core_set_id: string
    set_family: TREND_CONTINUATION | RANGE | BREAKOUT_RECLAIM | GENERIC
    configuration_content_digest: string   # required exact Set version binding
  snapshot:                                 # required; no trade-side field
    matched_at: RFC3339-timestamp
    market_snapshot_at: RFC3339-timestamp
    market_snapshot_id: string
    set_match_reference_price: decimal-string
    reference_price_basis: LAST_TRADED_PRICE
    reference_price_observed_at: RFC3339-timestamp
    reference_price_source: string
  matched_constituents:                     # required nonempty exact qualified occurrences
    - core_set_constituent_id: string
      trigger_id: string
      trigger_version: string
      trigger_occurrence_id: string
      qualified_condition_id: string
      qualified_at: RFC3339-timestamp
      evidence_available_at: RFC3339-timestamp
      evidence_digest: string
      metric_ids: [string]                  # required links to supplied metric observations
      reference_level_ids: [string]         # required links to supplied levels; may be empty
  metric_observations:                      # required, possibly empty only if no Position policy needs one
    - metric_id: string
      metric_version: string
      timeframe: string
      value: decimal-string                  # governed quantitative Metric value
      observed_at: RFC3339-timestamp
      available_at: RFC3339-timestamp
      source_ref: string
      evidence_digest: string
  instrument:                               # required; existing frozen market/venue identity
    tick_size: decimal-string
    metadata_revision: string
    metadata_as_of: RFC3339-timestamp
  volatility:                               # required where old Position formulas need it
    atr_15m: decimal-string
    atr_pct_15m: decimal-string
  reference_geometry:
    levels:                                 # required frozen factual levels, not preselected trade geometry
      - level_id: string
        level_type: string
        price: decimal-string
        timeframe: string
        formed_at: nullable-RFC3339-timestamp
        confirmed_at: nullable-RFC3339-timestamp
        available_at: RFC3339-timestamp
        source_metric: nullable-string
        age_seconds: nonnegative-integer
        relative_position: BELOW_REFERENCE | AT_REFERENCE | ABOVE_REFERENCE
  entry_context:                            # required; origin role, not a prechosen trade entry
    set_family: string
    thesis_reference_policy: REQUIRED | PREFERRED | NONE
    thesis_reference_level_id: nullable-string
    origin_binding: nullable-exact-origin-binding
  sl_context:                               # same structural rules; no prechosen protective side
    set_family: string
    thesis_reference_policy: REQUIRED | PREFERRED | NONE
    thesis_reference_level_id: nullable-string
    origin_binding: nullable-exact-origin-binding
  tp_context:                               # same structural rules; no prechosen target side
    set_family: string
    thesis_reference_policy: REQUIRED | PREFERRED | NONE
    thesis_reference_level_id: nullable-string
    origin_binding: nullable-exact-origin-binding
  situation_validity:                       # required Set-owned lifecycle binding
    valid_at_match: true
    expires_at: nullable-RFC3339-timestamp
    frozen_condition_record_id: string
    invalidation_policy_id: string
  set_numeric_policy_version: TT_SET_NUMERIC_V1
```

Metric `value` is a canonical exact decimal string under its declared metric version and numeric policy; Boolean Trigger qualification is carried by the qualified occurrence, not disguised as a numeric Metric. The future strict schema must pin exact formats and field requiredness before runtime use. A Position policy may consume only specifically versioned, present and causally available observations. The exact `origin_binding` structure, age calculation, Q18 serialization and `REQUIRED/PREFERRED/NONE` provenance constraints of v4/P4 remain where the role has an honest **market** meaning. A reference is not valid merely because its ID appears: origin, availability, type, timeframe and price must agree with the producing Trigger/configuration. Do not create a side-neutral reference by relabelling a side-selected protective swing.

## 3. Requiredness, causality and failure

Identity, provenance, matched constituents, snapshot, instrument, situation validity, reference geometry and contexts are mandatory containers. The versioned Set configuration defines which Metric and level evidence it exports; it does **not** need to know or pin a future Position configuration. A Position policy is compatible only if all of *its* required inputs are present in that frozen export. Missing Position-required evidence causes NO TRADE; it cannot trigger retroactive Set supplementation. An empty metric list is allowed only when a policy's complete decisions require no additional Metric beyond the preserved reference/ATR fields. Any **Set-required** Metric, occurrence, level, origin binding, source selector or timestamp that is missing, contradictory, nonunique, unavailable or later than `matched_at` invalidates handoff creation. Completed-candle and source-publication cutoffs remain mandatory; `available_at <= matched_at` alone is necessary but not sufficient if a candle/source was incomplete or unauthenticated. Numeric values retain the canonical exact-decimal/numeric-policy conventions. Every participant and content digest is stable under replay; a changed accepted content for the same identity is an integrity failure.

`qualified_condition_id` and `trigger_occurrence_id` attest that the configured Trigger actually fired in the matched formation epoch. They are not a substitute for factual evidence: any Metric or level needed to evaluate a Position side/price rule must be included as a typed value or exact reference. A condition specific to an upward breakout does not certify a downward breakout. If a Position policy needs evidence absent from this particular matched handoff, it returns NO TRADE/REJECT rather than querying future market data or guessing.

## 4. Reference geometry migration

The v4 `reference_geometry.levels` array contains factual level objects, but some **producers** select which protective swing or synthetic opposite context to export *after* a Set side is known. Under v5, export only actual available market levels with their existing provenance, without side-dependent pruning or fabricated counterparts. Position chooses protective/target candidates for its selected side under its own configured formulas. `entry_context`, `sl_context` and `tp_context` may keep a Set-origin market thesis reference only when that role's meaning survives removal of Set trade side. A REQUIRED side-specific stop/target role cannot be silently changed to NONE/PREFERRED or pointed to a synthetic other-side level; the Set/Position configuration must be versioned and migrated before a valid v5 handoff can be emitted. Preserve source-reference identity even if Position rejects the candidate for price geometry. Existing dynamic candidate hierarchies, strict favorable-side tests and tie-breakers remain Position rules when applicable, but cannot override an invalid REQUIRED producer binding.

## 5. Situation validity and cancellation lineage

`situation_validity` freezes the **identity** of Set's market invalidation/expiration policy, not the current mutable validity result and not an order-cancel command. Set persists the complete frozen condition locally and links it to the same `decision_cycle_id`/`set_result_id`. An explicit expiry is copied only if the configured situation truly has one; otherwise `expires_at` is null and no expiry is invented. Set's later `ORDER_CANCEL_SIGNAL` cites that situation and the placed order/tranche lineage; Lifecycle performs cancellation under the existing contract. A Position NO TRADE creates no Order Spec or order and needs no cancel signal. A side-sensitive old invalidation predicate must be migrated or explicitly bound to the later Position-selected side before it can monitor a v5-origin order. This preserves causal linkage without moving market monitoring into Position or cancellation execution into Set.

## 6. Position acceptance boundary and compatibility

Position first validates the complete v5 handoff. Invalid identity, schema, Set-required Trigger evidence, origin binding or source provenance fails closed at the **handoff-consumption boundary**, before a Position configuration is pinned or any v6 initial wire decision is emitted; no grant or order may follow. For a valid handoff, Position pins its configuration, then decides NO TRADE/REJECT for missing Position-policy inputs, expired situation when expiry applies, ambiguity, no side-supported qualified setup, or invalid Entry/SL/TP geometry. On an eligible side it calculates prices under existing compatible Position formulas, performs initial gross checks, and follows the unchanged grant/construction ordering. An initial APPROVE includes the **Position-selected** side in the versioned decision contract; a later Order Spec must match it exactly. Neither Portfolio nor Lifecycle may reverse it.

The v4 handoff and its schema/registry remain historically and operationally distinct. The v5 contract cannot be considered implemented until a strict schema, registry, Set producer, Position consumer, persistence/replay logic and focused tests are aligned. The separate [APPROVE_REJECT v6](APPROVE_REJECT_V6.md) removes the old `set_direction` gate from the initial Position decision. ORDER_SPEC v5 retains its required final side, now sourced from Position. No financial formula or venue constraint changes in this documentation revision.
