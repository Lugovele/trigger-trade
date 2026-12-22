# Canonical chain wiring plan V1

**Goal.** Connect the already implemented owner stores into one working loop under methodology v1.2.20 (MARKET_HANDOFF v4, APPROVE_REJECT v5), prove it on captured market data with a simulated exchange, and leave one port for the Bybit Demo adapter. v1.2.17 code stays inactive.

**Out of scope.** Mainnet, new trading formulas, new risk limits, changes to the legacy runtime, UI, schema migrations.

## 1. What exists and what is missing

Every owner has durable stores and deterministic evaluators. Only ORDER_SPEC, SUBMIT_AUTHORIZED and a final ORDER_EVENT are routed; every other message stops the worker with `handler_not_certified`.

| # | Edge | Existing owner logic | Wiring added |
|---|---|---|---|
| 1 | Portfolio → Set COINS | `CoinsScopeStore` | gate evaluation and publication; intake opens an epoch |
| 2 | market data → Set | Set resolution, historical evaluators | evaluation step at completed-5m cutoffs with re-arm gate |
| 3 | Set → Position MARKET_HANDOFF | `PositionOpportunityStore` | route |
| 4 | Position → Portfolio OPPORTUNITY_DECISION | `PortfolioGrantDecisionStore` | route; REJECT → new Coins evaluation |
| 5 | Portfolio → Position CAPITAL_AND_LIMITS | `PositionConstructionWorkflow` | route |
| 6 | Position → Portfolio CONSTRUCTION_RESULT | `PortfolioCurrentBookingWorkflow` | route plus held bucket in the same transaction |
| 7 | spec + authorization → Lifecycle | `LifecycleStartGateStore` | spec-first becomes a durable wait instead of a worker stop |
| 8 | Lifecycle → exchange | `LifecycleSubmissionStore` | execution pump over an execution port |
| 9 | Lifecycle → Portfolio ORDER_EVENT | cooldown, final receipt, accounting day | buckets, confirmation per coin, daily-loss latch, Coins evaluation |
| 10 | Lifecycle → Set ORDER_PLACED / terminal | `LifecycleSetSyncStore` | monitor activation and stop |
| 11 | Set → Lifecycle ORDER_CANCEL_SIGNAL | `F013PendingEntryMonitor` | monitor evaluation; durable cancel intent |

Fixes in existing code that the wiring needs:

- `portfolio_current_booking._capital_gates` sums held, reserved, filled and closing-retained capital, globally and per coin, as `portfolio_grants` already does.
- The worker accepts the consumer `Order Lifecycle`, which only the canonical loop requests; it is the name used by the cancel-signal producer and by the Set sync producer. Route tuples use the same name.
- `lifecycle_set_sync` publishes ORDER_PLACED only for the first acceptance (`ORDER_ACCEPTED`); otherwise only the four entry-terminal events. Any other Order Event produces no Set message. If fills are already known when acceptance is first observed, Lifecycle publishes ORDER_ACCEPTED first and the fill as the next revision.
- `lifecycle_order_events` gets one builder that takes quantities and acceptance evidence from the tranche ledger. The existing submission builder is not used on this path.
- `portfolio_cooldown` accepts an older revision only to supply a missing original acceptance time or to raise an acceptance conflict. It never reopens CLEARED, never replaces PROVEN with UNAVAILABLE, and never lowers the stored revision.
- `PortfolioAccountingDayStore` gets one method that turns a RECONCILING day with a null base into a PROVEN day, once, keeping posted results and the latch. A PROVEN base stays immutable.
- `claim_outbox` gets an optional message-type filter (section 6.4).

## 2. Modules

- `set_engine/rearm.py` — `SetRearmStore`. Owner state `SET / SET_REARM_STATE / {set_id}:{set_version}:{symbol}` with CONSUMED(matched cutoff, cycle id) or ARMED(reset cutoff, evidence). Updated by compare-and-set in the same transaction as the match.
- `portfolio_commitments.py` — pure apportionment (NUMERIC_POLICY §5) of one tranche into held / reserved / filled / closing-retained, and replacement of one tranche's contribution in `PortfolioState`.
- `services/canonical_chain.py` — `CanonicalChain`: one method per route above. Holds pinned configuration and a read-only facts port. No exchange import, no network call.
- `lifecycle_tranche_ledger.py` with a store over owner state `Lifecycle / LIFECYCLE_TRANCHE / {tranche_id}` — lifecycle state, last revision, execution and cashflow ids, quantities, acceptance evidence, cancel request, close intent id, time of the first unconfirmed protection, terminal marker. This is also where `SUBMISSION_FAILED` is durable, so no schema migration is needed.
- `services/canonical_execution.py` — `LifecycleExecutionPump`: the only caller of the execution port.
- `services/canonical_loop.py` — the host loop (section 6.4).
- `execution/canonical_port.py` — `CanonicalExecutionPort` protocol and normalized facts: `submit_entry`, `cancel_entry`, `observe`.
- `execution/simulated_exchange.py` — candle-driven simulator with its own state, separate from the bot database.
- `services/canonical_situation.py` — evaluates one symbol at one cutoff from candles, trades and instrument facts using the existing Research V1 evaluators; returns reset-predicate result, matched resolution request, handoff facts and the pending-order metric.

`CanonicalOwnerDispatcher` and `build_target_trading_worker` get one optional argument, `canonical_chain`. Without it, behaviour is unchanged: the new routes still fail closed with `handler_not_certified`.

## 3. Transactions and identities

- One message = one transaction: inbox record, owner state, outgoing messages, inbox/outbox completion.
- Every business identifier is derived from upstream identifiers (`decision_cycle_id` → decision, grant, plan, tranche, spec, booking, authorization, submission, client order id). Replay yields the same identifiers. The dispatch cutpoint is the one exception: it is random per attempt (section 6.1).
- Lock order everywhere (worker, pump, tick): Lifecycle tranche, Set rows, Portfolio state, accounting day, receipt. A step takes only the rows it needs, in that order.
- Handlers use time carried by messages or supplied by the caller; they never read the wall clock.
- A refused or unavailable step ends the cycle durably and triggers a Coins evaluation. It does not stop the worker. Integrity conflicts stop the affected work as described in section 6.4.

## 4. One situation, one cycle

Position answers every handoff with APPROVE or REJECT; unavailable facts give REJECT. A cycle therefore never ends silently with its OPEN in use.

1. One OPEN epoch yields at most one SET_RESULT. If the active epoch already has one, formation is not evaluated until the next OPEN. Reset evaluation still runs.
2. A match writes CONSUMED in the same transaction as SET_RESULT and MARKET_HANDOFF.
3. A new OPEN epoch does not clear CONSUMED. Only the reset predicate declared by the pinned Set version, evaluated as authoritative FALSE for a cutoff strictly later than the match, writes ARMED. The predicate is read from the Set version (`TR-R-029` for SET-R-001-V1, `TR-R-030` for V2), never hardcoded. A match then needs a strictly later cutoff.
4. Reset is evaluated at every completed-5m cutoff while CONSUMED, whether the coin is OPEN or CLOSE.
5. An evaluation blocked by CONSUMED creates no cycle, no SET_RESULT and no handoff.
6. Unmatched evaluations are not persisted as SET_RESULT, so they cannot occupy the epoch identity.

## 5. Portfolio

**Becoming LIVE.** Bootstrap writes a STALE state seeded with every enabled configured coin and zero buckets only when no state exists. Every process start, and every recovery after exchange facts could not be read, marks the existing state STALE and keeps its buckets.

**State health has two levels** (methodology v1.2.19 section 1). `PortfolioState.health` stands for the account: while it is not LIVE, every coin is stopped. `CoinPortfolioState.health` stands for one coin: an Order Event sets only its own coin to RECONCILING. A coin may trade only when both are LIVE. Capital and slots released by an event stay in the coin as `unconfirmed_released` and count against the global limits until the coin is confirmed; the buckets themselves show the release at once. Since v1.2.20 a problem of one coin stops only that coin: an event that reports SUBMISSION_UNCERTAIN, RECONCILING or MANUAL_INTERVENTION_REQUIRED, a newer event of a tranche whose capital was already released, an unknown create outcome, an order that stays unreadable after three reads, a failed attempt found later at the exchange and an Order Event that is not applied yet. Such a coin keeps `problem_reason` and counts against the global limits with at least its whole allocation (`problem_capital`, `problem_tranches`; refreshed by `ensure_day` when the day gets its base), and the daily limit counts its worst case, until it is confirmed. The account stops only at start or recovery, when the account stays unreadable, on an order or position the bot cannot explain (one system message to the owner), or on a blocked integrity conflict. An event or the confirmation of a coin never raises the account health; only the full confirmation does. A coin that is not in the state counts as STALE. The stored `health` column means the account only; the heartbeat names the unconfirmed coins.

**Facts before decisions.** In every cycle all ORDER_EVENTs for Portfolio are applied before any other message. If one remains undelivered, the account becomes STALE. While one is undelivered no OPEN is published and no create call is claimed.

**Confirmation.** The facts port returns an account snapshot: observation time, wallet capital, and open entry orders and positions by symbol and side. The account becomes LIVE only when all of this holds:

- the snapshot is not older than the newest applied Order Event and has complete coverage;
- exposure and live entry remainder per symbol and side equal the sum of the tranche facts Portfolio has applied;
- no tranche is in RECONCILING or MANUAL_INTERVENTION_REQUIRED, and no submission is uncertain;
- after a start, every nonterminal tranche with a dispatch attempt was observed at the exchange at least once and its Order Events were applied.

Otherwise it stays not LIVE, nothing new is opened, and the confirmation is retried on the periodic tick. Confirming the account confirms every coin.

While the account is LIVE, the snapshot is compared in every cycle that has complete supervision, no undelivered ORDER_EVENT and no new create call. A RECONCILING coin is confirmed by the first two conditions for its own symbol. A difference on a symbol and side without a tranche known from an Order Event, on a coin that is not RECONCILING, makes the account STALE at once. Any other first difference makes only that coin RECONCILING: the order may have filled between supervision and the snapshot. If the next comparison still shows a difference and Portfolio's own expectation did not change, the account becomes STALE. A snapshot that is missing or incomplete makes the account STALE. A snapshot counts only if the state revision is still the one from before it was read. A snapshot never erases a local hold; a hold without an Order Event is expected to be absent from the snapshot and does not block LIVE. Uncertain submissions do block it.

An unknown create outcome, an unreadable lookup or a failed supervision pass returns LIVE to STALE at once. While the account or the coin is not LIVE, a grant or a booking for that coin is refused. An entry that is already authorized keeps its hold and waits; it is created only after both are confirmed again and only if section 6.1 step 2 still allows it. While anything is unconfirmed the attempts recorded as failed are looked up again; an order found this way makes the account STALE before anything else happens.

**Order Events.** Portfolio stores per tranche the last applied `lifecycle_revision`, the commitment and a terminal tombstone. An equal or older revision, or any revision after the tombstone, changes no bucket; the same revision with different content is an integrity conflict. Lifecycle assigns revisions under the tranche row lock. Delivery order therefore does not matter: events carry cumulative quantities, so the newest one is sufficient. At close, closing-retained is computed from the event's `close_commitment_quantity_basis` and the immutable approved capital per unit, never from current buckets, so a skipped remainder cancellation does not inflate it. Older events may still supply acceptance evidence to cooldown under the rule in section 1. The tombstone concerns buckets only; final-result posting and receipts keep their own once-only identity.

**Coins.**

- Trading rules that forbid one direction are refused at startup: Set decides the direction and nothing after it may overrule that.
- The trading rules are fixed when the process starts. One setting is read again once per cycle, before any transaction, through `ChainConfiguration.enabled_coins`: which coins the owner allows now (the runtime uses `enabled_coins_from_rules(TradingRulesStore(path, timeout=1.0).get_current)`). A coin that is missing there, or that cannot be read, gets CLOSE and no grant or booking. A coin added to the rules joins the existing state at the next start.
- OPEN requires: account and coin LIVE, enabled symbol, proven accounting day, daily loss not reached, cooldown PASS, a free global and coin slot, free capital that gives at least the minimum tranche. Anything missing → CLOSE.
- A new OPEN is published when the last revision is CLOSE, or when the cycle of the current OPEN has ended or been booked. Portfolio knows the cycle of an OPEN from the handoff lineage: the decision carries `set_result_id`; SET_RESULT carries the OPEN revision of its epoch. Portfolio records `last cycle → OPEN revision` when the decision arrives. An ending cycle re-opens only if its OPEN revision is still the current one; otherwise only the CLOSE/OPEN status is evaluated.
- Evaluated after: decision, grant refusal, construction result, Order Event, confirmation, and on the periodic tick (cooldown expiry, day rollover, startup).

**Gates.** The capital, slot and daily-loss gates apply at grant and at booking; cooldown is checked for Coins and at booking. Booking re-reads state `FOR UPDATE` and counts all four capital buckets. Coins, grant and booking add `unconfirmed_released` capital and slots to the global limits.

**Daily loss.** The fraction in trading rules is converted once to the percent expected by `evaluate_daily_loss_gate`. The latch is written in the same transaction as the final result and blocks new OPEN, grants and holds until the next accounting day. An entry that was already authorized is not re-checked against the daily loss before create (PORTFOLIO_RULES section on the daily loss gate; SYSTEM_PROTOCOLS P1). It never closes positions or cancels protection. Accounting day base: verified wallet snapshot at the boundary instant only. No proof → entries blocked.

The day row is created at startup, at rollover and before posting a result. Without proof it is RECONCILING with a null base: entries are blocked, results still post and capital is still released. A later proof of the boundary value fills the base once. The same transaction replays the results already posted that day in posting order and sets the latch if the running total ever reached the limit.

## 6. Execution, duplicates and restart

### 6.1 Submission

1. `prepare` persists the intent with a client order id derived from the spec id.
2. Current venue facts are compared: precision, minimum quantity, minimum notional, maximum quantity, leverage. Incompatibility is a definitive failure without a create call. Missing facts leave the intent READY with its hold and are retried; the heartbeat names the reason. These checks are non-market only.
   Before them, in every loop cycle, the pump asks for permission for each READY intent, also while Portfolio is not LIVE. The answer is send, wait, or end with a reason. Portfolio ends an entry whose coin the owner has disabled (`COIN_DISABLED`); if the setting cannot be read, the entry waits (`TRADING_RULES_UNAVAILABLE`). Set ends an entry whose frozen conditions were TRUE (`SITUATION_INVALID`) or could not be evaluated (`SITUATION_UNAVAILABLE`) at any completed cutoff since the match, the match cutoff included. Ending uses the same path as a hard venue limit: no create call, SUBMISSION_FAILED, hold and slot released. Set keeps the next cutoff per decision cycle in owner state `SET / SET_ENTRY_CHECK / {decision_cycle_id}`, written first in the transaction of the match; one cutoff is evaluated per cycle, oldest first, and the intent waits (`SITUATION_CHECK_BEHIND`) until the latest one is done. Market facts are read outside the transaction; the result is written under the tranche row lock and advances the record by exactly one cutoff with compare-and-set. Every answer is kept with its evidence as `SET / SET_ENTRY_CHECK_RESULT / {decision_cycle_id}:{cutoff}`. A negative answer stays in the record, so a stop before the entry is ended cannot revive it. A missing or unreadable record is UNAVAILABLE. Only the predicate evaluation is shared with F013: no monitor state and no signal is written.
   While the account or the coin is not LIVE, a permitted intent stays READY with its hold (`ACCOUNT_NOT_CONFIRMED`).
3. Transaction A: lock the ledger row, then the intent, and require a nonterminal ledger and `READY_TO_SUBMIT`. In the same transaction, without a network call, require again: no undelivered ORDER_EVENT, the coin enabled, every cutoff completed by now checked and VALID, account and coin LIVE. Otherwise nothing is claimed and the intent waits for the next cycle. Lock order: tranche, submission, Set record, Portfolio state. A cutoff that completes after the claim belongs to the pending monitor. Write `SUBMITTING` with a cutpoint id freshly generated at random, the request timestamp chosen before this transaction and the receive window, commit. Only the caller that performed this transition may call create. Any other state means look up, never create. The failure in step 2 takes the same two locks in the same order and requires `READY_TO_SUBMIT` with zero attempts and a nonterminal ledger, so exactly one of the two transitions wins.
4. One exchange create call, outside any transaction. It carries exactly the stored request timestamp, which is never refreshed and never re-signed, so the venue itself rejects a call that a pause delayed beyond the receive window.
5. If the attempt was already ended by another process and the venue still answers "accepted", the order is adopted as in step 7, and the state becomes STALE in either case.
   Transaction B: accepted → `SUBMITTED`, ledger, ORDER_EVENT, Set sync. Definitive rejection → ledger `SUBMISSION_FAILED` and ORDER_EVENT. Timeout, duplicate client id, or any unrecognized answer → `SUBMISSION_UNCERTAIN`.
6. `SUBMITTING` and `SUBMISSION_UNCERTAIN` found at any time are resolved only by looking up the client order id. "Not found" ends the attempt only when the port reports authoritative absence from open orders, order history and executions, and the venue time of that lookup is later than the stored request timestamp plus the receive window plus the visibility margin declared by the port. The local clock is not used for this. A port that cannot guarantee the rejection of late requests must never report authoritative absence; the attempt then stays uncertain and capital stays held. The margin is an assumption about the venue and needs recorded evidence before the demo gate opens.
7. `SUBMISSION_FAILED` in the ledger is terminal. The pump never creates for such an intent, including one that failed in step 2 with zero attempts. A submission row in `SUBMITTING`, `SUBMISSION_UNCERTAIN` or `SUBMITTED` against a failed ledger that was not produced by that same attempt is an integrity conflict: it is looked up and reported, not skipped. The failed ledger record stores the cutpoint id of its attempt, so this can be decided after a restart. If such an order is found, it is supervised again, Portfolio stays not LIVE, and the tranche goes to MANUAL_INTERVENTION_REQUIRED with an alert.

### 6.2 Observation

- Quantities come only from execution ids seen at the port, deduplicated, never decreasing. The same id with different content is an integrity conflict.
- The port returns the exchange's original acceptance time with its source record. Lifecycle publishes it as PROVEN, including when it is recovered late; without it the status stays UNAVAILABLE and cooldown blocks the symbol. Receipt time is never substituted.
- Order Events on this path: ORDER_ACCEPTED, SUBMISSION_REJECTED, SUBMISSION_FAILED, PARTIAL_FILL, FULL_FILL, CANCELLED_ZERO_FILL, ENTRY_REMAINDER_CANCELLED, EXECUTION_RECONCILED (reconciling, manual intervention, cancel pending, close pending), POSITION_CLOSED_TP, POSITION_CLOSED_SL.

### 6.3 Exit and protection

- Take profit and stop loss are sent with the entry and are never repriced.
- The first exit execution acquires the close intent in the same transaction that records it; Portfolio then moves the whole commitment to closing-retained. If an entry remainder is live, a durable cancel request is written in that transaction and the pump cancels it. A racing entry fill joins the same intent.
- Filled quantity without confirmed protection → RECONCILING, new entries blocked. The entry remainder stays pending: the methodology gives no governed source for cancelling it here. If a second observation at least one minute later still does not confirm protection → MANUAL_INTERVENTION_REQUIRED with an error log and a worker heartbeat alert. The first unconfirmed time is durable, so a restart does not reset the minute. Protection confirmed later returns the tranche to its normal state. The bot invents no price and does not close by itself. The same check applies to the rest of a partly closed position. New fills, exits and cancel requests never lift RECONCILING or MANUAL_INTERVENTION_REQUIRED.
- CLOSED is published only with zero exposure, terminal entry remainder, terminal protection, resolved close intent and complete financial facts.

### 6.4 Host loop

One loop runs, in order: supervision (look up, observe, reconcile, requested cancels), pending-entry monitor and its messages, message worker, situation evaluation, new creates, periodic tick.

- The steps after the monitor run only when supervision finished in the same cycle.
- Failure texts of the exchange or the database are never stored or logged; only the type and the place are.
- Each tranche is supervised in its own transaction and its own error boundary. A failure on one tranche is logged and marks that tranche; the others continue.
- A connection or serialization error is retried on the next cycles; after three consecutive failures it is treated as blocking.
- A blocked message or any other persistence error sets the loop to BLOCKED: no formation evaluation, no grants or bookings, no new creates. The heartbeat shows BLOCKED with the reason. Clearing it needs a restart after the cause is fixed.
- In BLOCKED the safety path continues: supervision, the pending-entry monitor at its cutoffs, and delivery of ORDER_PLACED and ORDER_CANCEL_SIGNAL only, each message in its own error boundary and transaction. If the market input of the monitor is unavailable, `F013PendingEntryMonitor` itself records its one sticky MONITORING_UNAVAILABLE requirement and outbox message, and Lifecycle consumes that envelope and reconciles before cancelling. The loop never writes a cancel request of its own. If ORDER_PLACED cannot be delivered, the monitor takes the placement binding from the persisted Set sync payload. If the signal cannot be delivered, it is kept, retried and reported; no replacement is created. Filled exposure is never touched.
- The safety path runs the same way outside BLOCKED; it is not a second implementation.
- `TradingWorker.run_forever` keeps its current behaviour for existing callers; the new loop calls `process_once`.
- For any port that is not the simulator, the pump checks `NativeProfileConformanceReport.exposure_changing_enabled` immediately before create and refuses when it is false.

## 7. Pending-order invalidation

The frozen condition of SET-R-001 is the one declared in its governed definition: `BTC_CONTEXT_SCORE <= -0.70` for LONG, `>= 0.70` for SHORT; unavailable → fail-safe cancel, narrowed by methodology v1.2.20 section 4: a value that cannot be computed from complete data of its cutoff (late candle, a gap inside the window, short history, a failed computation) is missing data, `SituationEvaluator.pending_observations` returns None for it, and a placed order is never cancelled for it. The same record is evaluated before the create call (section 6.1 step 2). The monitor runs as soon as ORDER_PLACED is applied, with the latest completed cutoff, and then at every completed-5m cutoff. The last checked cutoff is durable; cutoffs missed during downtime are checked one per loop cycle: the newest first, then the others in order. After an INVALIDATION signal no further market checks are made; the cancel request stays active until Lifecycle confirms that the entry remainder has ended. After MONITORING_UNAVAILABLE the checks continue, because a later invalidation keeps its own cause and evidence. A cancel signal becomes a durable cancel request in the ledger; the pump cancels only the still-live entry remainder and reconciles the result.

## 8. Demo gate

The Bybit Demo adapter implements the same port. `NativeProfileConformanceReport.exposure_changing_enabled` stays the precondition for any create call on this path. This change does not alter the gate; enabling it needs recorded evidence for each unresolved requirement and its own review.

Required before any runtime entry point or real adapter:

- one process owns the schema exclusively; the ordinary trading worker must not consume messages of this chain (done in the Stage A launcher, `CANONICAL_DEMO_RUNTIME_PLAN_V1.md` section 2.5: own schema, advisory lock taken before migrating and checked every cycle, `CANONICAL_SCHEMA_OWNER` marker; the ordinary worker refuses a marked schema at start and at every cycle);
- an "accepted" answer to an already ended attempt is stored with its exchange order id, and Portfolio cannot be confirmed until that order is found or resolved; its possible position also counts in the worst-case daily loss (v1.2.20 section 2.2), which today covers only open ledgers (open, SEC-009, Stage B1);
- network errors of venue facts, snapshots and lookups are reported as missing facts, not as blocking failures (done: Stage A port, live source and loop; launcher integration test with a network outage);
- the repeated lookup of failed attempts is bounded (done in v1.2.20: `recent_failed_dispatches`, one hour after the request timestamp of the attempt; afterwards such an order is unexplained and stops the account);
- account and venue facts are read before a transaction opens, so a slow network call holds no locks (done: wallet read outside the unit of work, venue facts cache and market poll refreshed by the launcher before each loop cycle);
- the account snapshot reports its true observation time, and the normal delay between order data and position data is measured, so a slow snapshot is not taken for an unexplained difference (observation time done in the Stage A port; the normal delay stays open for Stage B0, it needs real orders);
- `enabled_coins` reads the owner's stored settings once per cycle, outside transactions (done in v1.2.20); `ChainConfiguration.notify` writes the owner's system messages (`owner_messages(MessageStore(path).create_message)`) (done: wired by the Stage A launcher);
- market data of a disabled coin, and BTC data, stays available while an order of that coin is at the exchange (done: the live source serves every coin of the pinned rules and BTC);
- market data that arrives after its cutoff is handled (done in v1.2.20 section 4): it is awaited for 60 seconds and requested up to three times; before submission a cutoff without data is deferred and two deferrals in a row end the entry; a placed order is never cancelled for missing data, its cutoff stays open and is checked when the exact data arrives. The market source of the runtime must offer `refresh(symbol, cutoff)` and report a cutoff without completed candles as missing; the runtime passes `CanonicalLoop(read_pause=...)` a real short pause between repeated reads (the default is none, for tests); a missed cutoff needs about three loop cycles before it is deferred, so the loop interval must stay short (seconds) (done: the live source offers `refresh` and reports such a cutoff as missing; the launcher passes `read_pause` of 1 s and waits 2 s between cycles);

## 9. Verification

Unit: re-arm and the predicates of both Set versions (`test_set_rearm.py`, `test_canonical_situation.py`), apportionment and the frozen close basis (`test_portfolio_commitments.py`), ledger (`test_lifecycle_tranche_ledger.py`), simulator (`test_simulated_exchange.py`), booking over all four buckets (`test_portfolio_current_booking_b8c.py`), older acceptance evidence (`test_portfolio_cooldown.py`), coin health and unconfirmed released capacity (`test_portfolio_state.py`, `test_portfolio_grants_b8b.py`, `test_portfolio_current_booking_b8c.py`).

Integration on PostgreSQL:

- full loop through the real worker, including the cancel signal and Set sync;
- rejected and refused branches; definitive rejection releases hold and slot once;
- two overlapping pumps and a restart after `SUBMITTING`: exactly one create call; duplicate client id is looked up, not failed; pre-create failure racing a create: exactly one wins; a second pump that sees no order while the first create call is in flight does not end the attempt; a pump paused after its last local check resumes after the attempt was ended: the simulator rejects the stale timestamp and no order exists;
- tranche A accepted before B is booked: B respects the global and coin cap;
- CLOSED delivered before an older OPEN event: buckets stay released;
- older acceptance after a zero-fill cancellation: cooldown stays cleared; a later proof starts it from the acceptance time;
- restart with a LIVE state and a fill that happened meanwhile: no OPEN, grant or booking before confirmation;
- close on a day without a proven base: result posted, capital released, entries blocked;
- loss beyond the limit, then proof of the base, then a profit on the same day: the latch holds;
- fill, open and closed events after the entry-terminal event do not reactivate the monitor;
- exit during a partial entry fill: remainder cancelled, full commitment retained until CLOSED;
- an event of one coin does not stop another coin; capacity it releases is not used by another coin before confirmation; an unexplained difference stops all coins; a fill between supervision and snapshot stops only its own coin; an undelivered event stops all coins;
- entry check before submission: condition TRUE or unavailable now, TRUE at a cutoff missed during downtime, coin disabled: no create call, hold released; still valid after the wait: one create call; a cutoff that completes, a coin that is disabled or a state that stops being LIVE between permission and claim: no claim; a stop right after a negative answer: the entry is never sent; disabling a coin does not change its order at the exchange;
- one blocked message: cancels and reconciliation of other tranches continue, a threshold crossed while blocked still cancels the live entry, no new creates;
- restart at every commit boundary, replayed messages, daily-loss latch, one situation across several OPEN epochs.

Replay: captured weeks of 2026-05-24, 2026-08-19 and 2026-09-23 through the same loop.
