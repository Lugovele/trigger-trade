# TriggerTrade methodology revision v1.2.19 — Independent coins and entry check before submission

**Status:** OWNER-APPROVED CANONICAL DOCUMENTATION (2026-12-20).

**Scope:** which coins an unconfirmed Portfolio state stops, and when an authorized entry that was not sent yet ends without an order.
**Retains:** the whole of revision v1.2.18. It does **not** change any numerical formula, risk limit, coin allocation, Entry, SL, TP or quantity rule, or any message contract.

## 1. Each coin is confirmed on its own

`methodology/PORTFOLIO_RULES.md` §§10–11 used one state health for the whole portfolio, so an Order Event of one coin stopped new entries of every coin. Coins are separate markets with separate capital allocations. Therefore:

1. An Order Event makes only its own coin `RECONCILING`. Until that coin is confirmed it gets no OPEN, no Capital and Limits, no hold and no new order. Other coins continue.
2. The whole portfolio is not `LIVE`, and every coin is stopped, when the state of the account itself is unknown: after a process start or recovery, when exchange facts cannot be read, when the outcome of a submission is unknown, when an order or position needs reconciliation or manual intervention, when an Order Event is known but not applied yet, when an event arrives for a tranche whose capital was already released, or when the account shows an order or position that no Order Event explains. An entry may fill between two readings of the exchange, so a first difference on a coin and side with the bot's own live order stops only that coin. If the next complete reading does not explain it, the whole portfolio stops. A difference where the bot has no order of its own, on a coin that is already confirmed, stops the whole portfolio at once.

   This exception keeps the older rule of `methodology/PORTFOLIO_RULES.md` §§10–11 for an unknown account state. It is not a new owner decision. Whether an unresolved order, position or submission of one coin should stop only that coin is an open question for the owner. Until it is answered, every coin stops.
3. The coin is confirmed by the same account facts as before: its exposure and live entry remainder equal everything Portfolio has applied.
4. The shared limits stay shared: global position cap, maximum open positions and daily loss limit. Capital and slots that an unconfirmed coin has just released stay counted against the global limits until that coin is confirmed. No other coin may use uncertain freed capacity. This applies to OPEN, to the grant and to the hold, for capital and for slots; several releases add up, and a restart keeps them. A disabled coin is confirmed like any other.
5. The daily result of a close is posted, and the daily loss latch set, when the Order Event is applied. It does not wait for the confirmation.

## 2. Set is asked before an order is sent

Until now the frozen Market Invalidation Inputs were evaluated only after `Order Placed`. An authorized entry that waited could therefore be sent although its market situation had ended. From this revision:

1. Before every create call Order Lifecycle asks Set, by `decision_cycle_id`, whether the frozen conditions of that cycle still hold. Set answers; Order Lifecycle does not inspect the market itself.
2. Set evaluates the same frozen record, with the same predicates and the same precedence as the pending-order monitor, at every completed-5m cutoff from the match to the present. The cutoff of the match itself is the first one. A cutoff that passed while the bot did not run is evaluated later and is not skipped.
3. The order may be sent only when every one of these cutoffs is VALID. This is checked again at the moment the create call is claimed, together with the state of the account and of the coin and with section 3.
4. If one of them is INVALID or UNAVAILABLE, the entry ends before submission: `SUBMISSION_FAILED`, no create call, hold and slot released. The answer is stored with its evidence and is final: the entry is never sent later, also after a restart. There is no cooldown, and the situation stays used.
5. Waiting itself still has no time limit. SYSTEM_PROTOCOLS P1 and PORTFOLIO_RULES §42 stay valid: only the conditions above, a disabled coin and a hard venue limit end a waiting entry. A CLOSE of the coin for another reason, such as cooldown, limits or daily loss, does not.
6. This check is not the pending-order monitor. It creates no monitor state, no `Order Cancel Signal` and no new message between owners. After `Order Placed` the monitor works as before.

## 3. A disabled coin leaves the cycle

When the owner disables a coin in the trading rules, an authorized entry of that coin that was not sent yet ends in the same way as in section 2.4. The coin gets no OPEN, no grant and no hold, as before. The change works at once, without a restart. If the setting cannot be read, the entry waits, open coins get CLOSE, and a grant or hold in progress is refused. All other trading rules stay fixed for a started cycle. Only an entry without any submission attempt ends this way; an attempt already made is looked up.

An order that is already at the exchange and an open position are not changed by this. They keep their monitor, take profit and stop loss, as `methodology/SET.md` requires after a CLOSE. Market data of the coin, and BTC data for the context condition, stays available until the entry remainder has ended.

## 4. Clauses that this revision narrows

The texts below stay in force except for the point named here.

| Clause | Narrowed by |
|---|---|
| `methodology/PORTFOLIO_RULES.md` §§9–11, 34, 41.1 and invariant 31: one state health | Section 1: health of the account and health of each coin |
| `methodology/PORTFOLIO_RULES.md` §39: only a hard venue constraint blocks native execution | Sections 2 and 3 |
| `methodology/SET.md` §14A, §15.2, Part IV §§12, 12A and invariant 14: frozen conditions are used only after `Order Placed` | Section 2: they are also evaluated before submission. Monitoring itself still starts after `Order Placed` |
| `SYSTEM_PROTOCOLS.md` P1–P3: only non-market checks before submission | Sections 2 and 3. Order Lifecycle still makes no market check of its own |
| `SYSTEM_PROTOCOLS.md` P17: later rule changes do not affect a started cycle | Section 3: disabling the coin does |
| `methodology/POSITION_RULES.md`: only P2 checks before submission, Set owns invalidation after placement | Section 2 |
| `methodology/ORDER_LIFECYCLE.md` §§4, 37, 41: technical checks only; reason codes | Sections 2 and 3. New reason codes: `SITUATION_INVALID`, `SITUATION_UNAVAILABLE`, `COIN_DISABLED` |

## 5. Version identities

| Identity | Meaning |
|---|---|
| v1.2.15 | Frozen baseline, Git `e3aaa67`. |
| v1.2.16 | Last-traded-price as-of change, Git `5a2b6c2`; retained. |
| v1.2.17 | Position-owned side; withdrawn, kept as history, never activated. |
| v1.2.18 | Set-owned side and one cycle per situation; retained. |
| v1.2.19 | This revision. |

No earlier research configuration, artifact or result is changed or retrospectively certified. This document does not claim runtime, demo or live certification.
