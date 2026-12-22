# Canonical chain on Bybit Demo: runtime launch plan V1

**Status:** DRAFT for architecture and security re-review. Owner decisions of 2026-12-22 recorded (section 6).

**Scope:** the process that runs `CanonicalLoop` continuously against the Bybit Demo account with the
owner's settings and messages. It closes the preconditions of `CANONICAL_CHAIN_WIRING_PLAN_V1.md`
section 8 that a runtime entry point needs. Mainnet is impossible on this path.

## 1. Stages

- **Stage A (this unit): observe-only.** Live market data, Set matching, Portfolio confirmation against
  the real demo account, the accounting-day proof and owner messages. No create or cancel call can
  leave the process. Three independent guards: `NativeProfileConformanceReport.exposure_changing_enabled`
  stays `False` (the pump checks it before every create), the Stage A adapter has no write path, and
  the transport refuses everything but GET to the demo host. A read-only key is not required (6.5).
- **Stage B0: conformance probe.** Owner-approved small post-only demo orders far from the market,
  then cancelled, to record evidence for each unresolved native-profile requirement (accepted-time
  provenance, TP/SL linkage, protected quantity, visibility margin for ABSENT, order-to-position delay).
- **Stage B1: entries on demo.** Create signed with `EntryOrder.requested_at` (never re-signed), TP/SL
  and `positionIdx`, cancel; `exposure_changing_enabled` depends on recorded evidence (own review);
  SEC-009 closed (a late "accepted" answer to an ended attempt is stored with its exchange order id,
  blocks confirmation until resolved and counts in the worst-case daily loss).

## 2. Stage A components

### 2.1 Demo-only transport (`exchanges/bybit.py`)

- `DEMO_HOST = "api-demo.bybit.com"`; `demo_only_transport(inner)` refuses, before any socket opens,
  every request that is not exactly: method `GET` (allowlist, not a POST denylist); scheme https;
  lowercased host equal to `DEMO_HOST` with no user info and no port; `urlsplit(url).path` equal to an
  allowlisted path (no prefix match, no `%`-encoding, no `..`, no fragment). The base URL comes from
  the adapter's own constant, never from `BybitConfig.base_url` or the environment (SEC-029).
- **No redirects (SEC-027):** the inner transport uses an opener whose redirect handler refuses every
  3xx (a 3xx is a failed read; no second request, so the key headers never reach another host),
  `ProxyHandler({})` (environment proxies ignored) and the default verifying TLS context.
- Response body capped at 8 MB; larger counts as a failed read (SEC-034).
- Client-side rate limiter per path with a global ceiling below Bybit's published limits; after
  retCode 10006 or HTTP 403/429 a backoff with jitter, and the result is missing facts, never
  BLOCKED or ABSENT; the start backfill is spread over several cycles; throttle counts in the
  heartbeat (SEC-031).
- Per-path request counters; GET/POST counts go into the heartbeat (`post_calls` must stay 0).
- Signed GETs use `recv_window` of at most 5 s.
- `linear_symbols` allowlist argument for linear calls (today only BTCUSDT passes `_linear_symbol`);
  the legacy default stays unchanged. Physical symbols via `instrument_symbol_for_logical_symbol`.
- New read paths: `/v5/market/recent-trade`, `/v5/account/transaction-log`, `/v5/account/info`,
  `/v5/user/query-api`, paginated `order/realtime` and `position/list` with `settleCoin=USDT`.

### 2.2 Ports (`execution/bybit_canonical.py`)

`BybitCanonicalPort` implements `CanonicalExecutionPort` and `AccountFactsPort` over a
`ReadOnlyBybitReader` that has no create or cancel method.

- `hard_facts`: an in-memory instruments cache, refreshed outside transactions (start and every
  ~10 min; older than 1 h gives `None`). Never raises.
- `venue_facts` (ChainConfiguration): a pure read of the same cache. `None` unless `account/info`
  and `position/list` prove hedge mode and isolated margin. In Stage A only, cross margin
  (`REGULAR_MARGIN`) and one-way mode are accepted too (6.5) and reported in the heartbeat; the facts
  still describe the isolated hedge profile, so Stage B must not create orders from them on such an
  account.
- `snapshot`: all USDT linear positions and open entry orders, paginated; positions read before and
  after orders; any mismatch or unfinished page gives `complete=False`. `observed_at` is the earliest
  venue `time` of the responses; the measured spread goes into `evidence_id`. Every symbol is included,
  so an unexplained position is visible.
- `wallet_capital_at(T)`: from the transaction log and the current wallet balance; any gap in the
  log gives `None` (field meanings to be confirmed on demo).
- `observe`: realtime and history by `orderLinkId`, executions with fees, funding from the log.
  In Stage A it never returns ABSENT and gives `acceptance=None`.
- `submit_entry` returns `REJECTED("CREATES_NOT_ENABLED")` with no network call; `cancel_entry` is a
  logged no-op.

### 2.3 Live market source (`market_data/bybit_live_source.py`)

`BybitLiveMarketSource` with `inputs(symbol, cutoff)`, `last_traded_price`, `refresh(symbol, cutoff)`.

- **Past cutoffs (R2):** `inputs` cuts the stored series of the coin and of BTC to candles whose close
  time is at or before the cutoff, so a backlog, open or deferred cutoff is served from history; a gap
  in the history at that cutoff gives `None`. A gap here means a minute not yet known. A minute
  proven absent at the venue (the venue answered after it closed and did not return it) is left out,
  as in the captured research data, and each metric applies its own continuity rule; so one venue
  gap does not hide a symbol, or every coin through BTC, for the whole lookback. The last minute
  before the cutoff is never skipped.

- About 32 days of completed, gap-checked 1m candles per symbol (classifier lookback 30 UTC days,
  warmup 14), backfilled at start, then fetched incrementally; the forming candle is excluded by
  venue time.
- `inputs` returns `None` unless the last completed candle of the coin and of BTC ends exactly at the
  cutoff (the gate item "a cutoff without completed candles is missing").
- Trade tape: `/v5/market/recent-trade` polled each cycle; continuity proved by overlapping trade
  ids; the window [cutoff-5m, cutoff) is complete only when the tape was continuous since before it
  and a response with venue time after the cutoff arrived.
- **Tape gaps never hide candles (R1):** `inputs` returns `None` only when candles are incomplete.
  With an incomplete tape it returns the candles with `raw_trades_pages=()`: triggers that need
  trades are UNAVAILABLE (no match), while the candle-only check of a placed order
  (`BTC_CONTEXT_SCORE`) still works. `refresh` can fetch candles again but cannot restore past trades.
- Heartbeat counters per symbol: tape gaps, cutoffs served and missing, candle gaps (O1).
- Serves every coin of the pinned rules, enabled or not, and BTC.
- Never raises; failures are logged by type only.

### 2.4 Existing code (section 8 gate items)

- `canonical_loop._tick`: no `wallet_capital_at` inside a unit of work. The unproven day boundary is
  read in a short transaction, the account is read outside it, the value is passed to `ensure_day`.
- `canonical_execution`: an exception from `hard_facts` counts as `None`; an exception in `_observe`
  counts as UNKNOWN. `canonical_situation.evaluate`: any exception of the market source counts as
  unavailable data (type logged only), not a blocked loop.
- Observe-only entries (owner decision 6.1): with `CanonicalLoop(entries_enabled=False)`, where
  `_entry_permission` would send, the loop first asks the normal create refusal (`_create_refusal`:
  coin LIVE, events applied, entry check not deferred) in a short transaction; only when it returns
  none does it end the entry with `CREATES_NOT_ENABLED` through the existing `_fail_before_create`
  path (zero attempts, hold and slot released); otherwise the entry waits as normal. Before that end
  the same venue-limit check as a real create runs (`_checked_order`, shared with `_submit_one`):
  no venue facts means waiting (`VENUE_FACTS_UNAVAILABLE`), a hard venue limit ends the entry with
  that limit's code. So a "would have entered" record never claims more than a real create would
  have had.
- Late market facts for formation: when the situation of a cutoff is unavailable because inputs are
  missing or the source failed, the loop does not use the cutoff up; it asks again in the next cycles
  until the next cutoff begins, then records it as unavailable and counts it per coin
  (`cutoffs_given_up` in the heartbeat). The bound is the cutoff period itself; a different bound is
  an open owner decision (section 5).
- Publication grace (`FINAL_GRACE`, 5 s, technical): a candle, or the trade-tape window of a
  cutoff, counts as final only once the venue clock is that far past its close, so the last trade or
  the last update of the candle is not missed and live inputs match the archived research data.

### 2.5 Launcher (`services/canonical_demo_runtime.py`)

`python -m triggertrade.services.canonical_demo_runtime --bybit-demo --observe-only [--once]`,
also the process role `canonical-chain-demo`.

- At start, logs the coins enabled in the current rules version that the pinned version lacks
  (the loop ignores them) (O2).
- Refuses to start without `--bybit-demo` and `TRIGGERTRADE_CANONICAL_CHAIN_DEMO=enabled`, without a
  passing `validate_bybit_demo_runtime_env`, with live trading configured, without `--observe-only`
  in Stage A, with a key the venue does not confirm, or with clock skew over 1 s against `/v5/market/time`
  (re-checked every cycle; skew stops the cycle, not the process). Skew is measured against the
  venue `time` in milliseconds at the midpoint of send and receive; a round trip over 1 s is itself
  a failed check (SEC-032).
- **Key check (SEC-030, changed by decision 6.5):** start only when `/v5/user/query-api` gives
  `retCode == 0` and `result.readOnly` is exactly the integer 1 or 0 (missing, null, a string or
  anything else refuses). Re-checked about every hour; a failed check stops the cycles. Nothing of the
  response (api key, uid, IPs, permissions, note) is stored or logged; only `READ_ONLY` or
  `READ_WRITE` and its time.
- The adapter builds its own demo `BybitConfig` and ignores env URL overrides.
- Secrets: `merged_runtime_env` + `load_bybit_credentials`; nothing of the env, config, response
  bodies or exception messages is logged. Tests assert that a fake key and secret never appear.
- **No exception text (SEC-033):** the new modules log failures only through `describe_failure`
  (type and place); no `exc_info` and no `.exception(` (a test searches their source). Owner
  messages and heartbeat metadata hold only symbols, reason codes, counters and times: no balances,
  account ids or key fragments.
- **SEC-007 / SEC-028, schema ownership:**
  - a dedicated `TRIGGERTRADE_CANONICAL_POSTGRES_SCHEMA`; refused, regardless of letter case, when it
    is `public` or equals `TRIGGERTRADE_POSTGRES_SCHEMA`, and refused when the schema already has
    TriggerTrade tables but no `CANONICAL_SCHEMA_OWNER` marker;
  - order at start: take the lock, then migrate, then write the marker, so two launchers started
    together cannot both migrate;
  - the lock is a session-level `pg_try_advisory_lock` whose key is a stable hash of
    `canonical:<schema>`, held on its own connection with TCP keepalives;
  - before every cycle the process checks on that connection that it still holds the lock
    (`pg_locks`, own `pg_backend_pid()`, granted). If the connection or the lock is lost, the loop
    stops and the process exits; it never takes the lock again (R3, stricter than retaking);
  - the ordinary trading worker refuses a schema with the marker, at start and before each cycle.
- Settings and messages: the rules version current at start, `TradingRulesStore(db_path).get_current()`,
  is pinned for the life of the process and its id logged (must be LONG_SHORT); `enabled_coins_from_rules(TradingRulesStore(db_path, timeout=1.0).get_current)`;
  `notify = owner_messages(MessageStore(db_path).create_message)`; `clock = datetime.now(UTC)`.
- Each cycle, outside transactions: refresh the instruments cache, poll trade tapes, check skew; then
  `loop.run_once()`; then `stop.wait(2.0)`. `read_pause = lambda: stop.wait(1.0)`.
- Heartbeats on the canonical schema.

## 3. Tests (no network)

- Unit: demo guard (mainnet hosts, http, `@`/suffix tricks, ports, encoded and prefix paths, every
  method but GET refused; a 302 to another host makes no second request and leaks no key; oversized
  body; rate limiter and backoff; counters), read-only check (exact integer 1 only; nothing of the
  response stored or logged), skew measurement, no `exc_info`/`.exception(` in the new modules, client
  reads (paging, symbol allowlist, no secret in errors), port (mapping, `None` on every failure kind,
  snapshot completeness and venue time, wallet history cases, never ABSENT, zero calls for
  submit/cancel), live source (forming candle, exact cutoff, a past cutoff served from history with
  later candles stored, gaps, refresh window, tape continuity, a tape gap with complete candles keeps
  the pending check AVAILABLE and makes no match, disabled coin and BTC served, never raises),
  observe-only refusal checked before `CREATES_NOT_ENABLED`, situation (source error is unavailable data),
  launcher refusals, process role.
- Integration (PostgreSQL), process built by the real builder with a scripted fake transport:
  zero POST; account LIVE after confirmation; day proven; unexplained position stops entries and
  writes one owner message; entry ended `CREATES_NOT_ENABLED` with hold released; no transport call
  while a unit of work is open; second process refused before migration; a schema with ordinary
  tables and no marker refused; the lock connection dropped while running stops the process;
  ordinary worker refuses the schema; network outage gives missing facts, not BLOCKED.
- Manual smoke check by the owner after the demo key is in `.env`: `--once`, then at least
  24 h across UTC midnight, then a short network cut.

## 4. Out of scope

The normal delay between order data and position data is measured in Stage B0 (it needs real
orders); Stage A records only the spread inside one snapshot.

Create and cancel calls, the conformance probe, changes to `exposure_changing_enabled`, WebSocket
feeds, mainnet, any change of demo account settings.

## 5. Risks

- Manual trades on the same demo account look unexplained and stop all entries.
- REST trade tape can have gaps in busy minutes; those cutoffs cannot match.
- Demo public data may differ from mainnet data used in research; the smoke check compares them.
- About 32 days of 1m candles for ~10 symbols kept in memory.
- Open owner decision: how long formation may wait for late market facts of a cutoff; Stage A uses
  the cutoff period (until the next cutoff begins) and counts every cutoff given up.
- `FINAL_GRACE` (5 s) is an assumption; the smoke check measures how late Bybit Demo publishes the
  last candle and trades, and compares live inputs with the archive for the same cutoffs.
- The ATR percentile reference starts at cutoff − 32 days live and at the warm-up start in replay,
  so the earliest reference days can differ slightly (Wilder seeding); one proven-absent minute makes
  the 15m ATR percentile unavailable for the lookback in both, as in research.

## 6. Owner decisions (2026-12-22)

1. Two stages: observe-only first; orders on demo only after the probe, as a separate step with the
   owner's consent.
2. An entry found in observe-only ends at once as "would have entered"; capital and the coin slot
   are released.
3. The demo account is used by the bot only (no manual trades); the owner sets hedge mode and
   isolated margin; the bot only checks them.
4. The pinned rules are the version current in the owner's settings at start (must allow both
   directions).
5. The existing demo key is used although it can write, and the margin mode stays as it is on the
   account (cross). The owner found no position-mode option on Bybit, so one-way mode is accepted
   while observing too. This replaces decision 3 for Stage A; Stage B needs isolated margin and
   hedge mode again, or its own decision.
