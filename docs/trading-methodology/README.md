# TriggerTrade — Canonical Specification Documentation

## Owner-approved responsibility revision

**Current canonical methodology revision for new designs:** `v1.2.17`.

The canonical **documentation target** for trade-decision ownership is
[`revisions/v1.2.17/README.md`](revisions/v1.2.17/README.md). It supersedes
the specific Set/Position/Market Handoff responsibility clauses identified
there. Position Rules owns final LONG/SHORT/NO TRADE, Entry, SL, TP and
post-grant quantity. Set owns market-situation analysis and does not bind a
trade side. Active runtime paths still implement the earlier contract
versions. Inactive, explicit opt-in v1.2.17 schemas and code exist, but they
are incomplete and not activated. Do not interpret this documentation
revision as runtime conformance.

The complete v1.2.15 frozen baseline remains identifiable at Git commit
`e3aaa67`. Commit `5a2b6c2` added
the subsequent v1.2.16 market-data as-of contract change; v1.2.17 retains
that unrelated change. Earlier clauses remain historical evidence and are
not binding where the v1.2.17 revision explicitly supersedes them.

## Historical baseline metadata

**Package revision:** `v1.2.15`
**Status:** `IMPLEMENTATION SPECIFICATION BASELINE`  
**Approval:** `APPROVED FOR IMPLEMENTATION`

At the v1.2.15 freeze, this package contained the then-active TriggerTrade specification documentation and governed schemas. Package revision `v1.2.15` identifies that historical baseline. Stable numeric-policy IDs and individual wire contract versions are independent version domains and are not changed merely by a package revision.

Included:
- four methodology documents;
- shared system protocols and identifier lineage;
- nine business contracts;
- three API contracts plus the native factual profile;
- current strict schemas and numeric policies;
- the architecture diagram.

Excluded:
- prior audits and reviews;
- remediation registers and change histories;
- historical package snapshots;
- evidence bundles and counterexample reports;
- validation logs and generated validation results;
- executable regression harnesses and historical fixtures;
- manifests and package hashes from prior review cycles.

Package v1.2.15 is behaviorally equivalent to the approved v1.2.13 baseline; changes are limited to editorial/navigation cleanup and package metadata. Approval applies only to the implementation specification, not to backend, database, adapter, native-exchange, production-deployment or live-trading certification. Runtime/native conformance remains a separate implementation-stage obligation.
