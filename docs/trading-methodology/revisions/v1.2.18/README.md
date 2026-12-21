# TriggerTrade methodology revision v1.2.18 — Set-owned trade side

**Status:** OWNER-APPROVED CANONICAL DOCUMENTATION (2026-12-19).

**Scope:** trade-side ownership, and one clarification of Set re-arm across OPEN epochs.
**Withdraws:** the whole of revision v1.2.17. It does **not** change the v1.2.16 last-traded-price as-of rule, any numerical formula, risk limit, portfolio allocation, order-management mechanic or business edge.

## 1. Trade side

- Set resolves LONG or SHORT as part of the matched situation. A situation without a resolved side is not matched and produces no handoff.
- The side is immutable downstream. Position approves or rejects the opportunity exactly as handed over; it does not select, infer, reverse or re-resolve a side.
- Position continues to own Entry, SL, TP, quantity and leverage. Portfolio continues to own capital, limits, hold and authorization. Order Lifecycle continues to execute only.

Clauses of the v1.2.15 baseline that v1.2.17 had superseded are binding again, in particular the Set-owned-direction invariants of `methodology/SET.md` and the Position decision sequence of `methodology/POSITION_RULES.md`.

## 2. Contracts

| Contract | Normative version |
|---|---|
| MARKET_HANDOFF | v4 |
| APPROVE_REJECT | v5 |
| All other business contracts | unchanged |

MARKET_HANDOFF v5 and APPROVE_REJECT v6 are withdrawn targets. Their schemas and code may remain in the repository as inactive history; no active path may enable them.

## 3. One situation, one decision cycle

`methodology/SET.md` §2.1A makes every effective OPEN a new formation epoch, and §§17–20 exclude immediate re-arm because one long-lived TRUE configuration could otherwise match repeatedly. This revision states how the two combine:

1. A match consumes the situation, whatever happens to it next: Position REJECT, Portfolio refusal, construction failure, exchange rejection, cancellation, fill or close.
2. A later OPEN creates a new epoch but does **not** by itself re-arm the Set. The re-arm condition is tracked per `set_id` + `set_version` + `symbol` and survives epoch changes and restarts.
3. The re-arm condition is the reset predicate declared by the Set version; a Set version that declares none uses an authoritative formation result of FALSE. It must be evaluated for a Set cutoff strictly later than the match. UNAVAILABLE, missing or stale evidence never re-arms.
4. Until it is met, a TRUE formation is not a fresh opportunity: no `decision_cycle_id` and no handoff are created.
5. After it is met, the next match is a fresh opportunity with a fresh `decision_cycle_id`, including while an earlier cycle is still pending, subject to every Portfolio gate.

## 4. Version identities

| Identity | Meaning |
|---|---|
| v1.2.15 | Frozen baseline, Git `e3aaa67`. |
| v1.2.16 | Last-traded-price as-of change, Git `5a2b6c2`; retained. |
| v1.2.17 | Position-owned side; withdrawn, kept as history, never activated. |
| v1.2.18 | This revision. |

No earlier research configuration, artifact or result is changed or retrospectively certified. This document does not claim runtime, demo or live certification.
