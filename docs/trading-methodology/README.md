# TriggerTrade — Canonical Specification Documentation

## Owner-approved responsibility revision

**Current canonical methodology revision:** `v1.2.20`.

[`revisions/v1.2.20/README.md`](revisions/v1.2.20/README.md) is binding: a
problem of one coin stops only that coin, reads are retried, and market data
that is late or missing at a 5-minute cutoff is awaited and deferred instead
of cancelling. It retains
[`revisions/v1.2.19/README.md`](revisions/v1.2.19/README.md), in which an
Order Event stops only its own coin until that coin is confirmed, and Set is
asked about the frozen conditions before every order is sent. That revision
retains [`revisions/v1.2.18/README.md`](revisions/v1.2.18/README.md) in full. Set
owns the LONG/SHORT side as part of the matched situation; the side is
immutable downstream. Position Rules approves or rejects the opportunity and
owns Entry, SL, TP, quantity and leverage. MARKET_HANDOFF v4 and
APPROVE_REJECT v5 are the normative contracts. One situation creates at most
one decision cycle until the Set re-arms.

Revision v1.2.17, which had moved the side to Position, is withdrawn. Its
documents, schemas and code remain only as inactive history.

The complete v1.2.15 frozen baseline remains identifiable at Git commit
`e3aaa67`. Commit `5a2b6c2` added the subsequent v1.2.16 market-data as-of
contract change, which v1.2.18 and v1.2.19 retain.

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
