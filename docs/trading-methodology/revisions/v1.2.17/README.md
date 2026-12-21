# TriggerTrade methodology revision v1.2.17 — Position-owned trade decision

> **WITHDRAWN.** Superseded by [methodology revision v1.2.18](../v1.2.18/README.md). Kept as history.

**Status:** OWNER-APPROVED CANONICAL DOCUMENTATION; IMPLEMENTATION PENDING.

**Scope:** responsibility and contract correction only.
**Supersedes:** the conflicting trade-side and handoff clauses of the frozen v1.2.15 baseline and the later v1.2.16 market-data amendment's inherited side assumptions. It does **not** change the v1.2.16 last-traded-price as-of rule, numerical formulas, risk limits, portfolio allocation, order-management mechanics or four business edges.

## Authority and reading order

This directory is one **versioned amendment** to the existing canonical package, not a second trading system. For the topics listed below, read in this order:

1. [SET_AND_COMPONENTS.md](SET_AND_COMPONENTS.md) for ownership, Set situation semantics, temporal/lifecycle changes and supersession.
2. [MARKET_HANDOFF_V5.md](MARKET_HANDOFF_V5.md) for the replacement matched-situation contract.
3. [POSITION_RULES.md](POSITION_RULES.md) for the revised Position decision sequence and compatibility of existing formulas.
4. [APPROVE_REJECT_V6.md](APPROVE_REJECT_V6.md) for the consequent Position→Portfolio initial-decision boundary.
5. Unchanged clauses of the existing `docs/trading-methodology/` package, including `SYSTEM_PROTOCOLS.md`, four methodology files, remaining business contracts, API contracts and numeric policies.

The owner-supplied `architecture/TRIGGERTRADE_ARCHITECTURE_AND_DATA_FLOWS.png` v1.0 (2026-09-11) retains the four components and existing edges. The v1.2.17 documents have precedence **only for the explicitly identified ownership/side/contract topics**. Old text remains an accurate description of the historical v1.2.15/v1.2.16 designs, but is not a second binding instruction for new v1.2.17 designs. In particular, a later statement in an old Part II/III/IV must not override this amendment merely because it has a more specific section number.

## Version identities and implementation state

| Identity | Historical/new meaning |
|---|---|
| v1.2.15 | Frozen baseline at Git `e3aaa67`; historically identifiable and unchanged in that revision. |
| v1.2.16 | Subsequent market-data as-of change at Git `5a2b6c2`; inherited here without reversal. The package README remained labelled v1.2.15 while the schema README was updated to v1.2.16. |
| v1.2.17 | This owner-approved **methodology revision**, with MARKET_HANDOFF **v5** and APPROVE_REJECT **v6** as normative target contracts. |
| MARKET_HANDOFF v4 / APPROVE_REJECT v5 | Historical and currently implemented wire contracts. Their schemas, registry and executable validators are unchanged by this documentation task. |
| MARKET_HANDOFF v5 / APPROVE_REJECT v6 | New documentation contracts. No strict wire schema, registry, runtime support or migration is claimed. Until implemented, no component may emit these versions as if validated by the old schema. |

The root `README.md`, `business-contracts/README.md`, `schemas/README.md`, schema and contract registry still describe the **implemented baseline** where they list old versions. Their old side-ownership statements are superseded as methodology requirements for future implementation. `ORDER_SPEC` remains version 5: its LONG/SHORT represents the **Position-selected** final side under v1.2.17; its shape and financial fields are unchanged. `CAPITAL_AND_LIMITS`, `SUBMIT_AUTHORIZED`, `ORDER_CANCEL_SIGNAL`, `ORDER_PLACED` and `ORDER_EVENT` keep their current versioned identities and nonconflicting mechanics.

No prior J3–J7 configuration, historical artifact or financial result is changed or retrospectively certified. New research must record v1.2.17 and the contract/policy versions actually implemented and used. See [the migration plan](../../../architecture/POSITION_OWNED_TRADE_DECISION_MIGRATION_PLAN_V1.md).
