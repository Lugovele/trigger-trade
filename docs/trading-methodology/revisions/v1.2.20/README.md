# TriggerTrade methodology revision v1.2.20 — A problem of one coin stops only that coin

**Status:** OWNER-APPROVED CANONICAL DOCUMENTATION (2026-12-21).

**Scope:** which problems stop one coin and which stop the account; how a stopped coin counts against the shared limits; repeated reading of exchange facts; late or missing completed-5m data; where the enabled coins are read.
**Retains:** the whole of revision v1.2.19 except the points named in section 6. It does not change any Entry, SL, TP or quantity rule, any coin allocation, any limit value, or any message contract. It changes how a stopped coin is counted against the global position cap, the maximum open positions and the daily loss limit (section 2).

## 1. A problem of one coin stops only that coin

Owner decisions of 2026-12-21:

- an unresolved problem of one coin must not stop the other coins (this answers the open question of v1.2.19 §1.2);
- only the bot trades on the account, so an order or position that the bot cannot explain means that something went wrong: the bot stops and tells the owner.

1. **Ordinary event.** An applied Order Event, such as a fill or a close, makes its coin `RECONCILING` until the next complete account reading confirms it, as in v1.2.19 §1.1. Capacity it has just released stays counted, as in v1.2.19 §1.4.
2. **Problem of the coin.** Each of the following stops only its own coin, until a complete account reading confirms it:
   - the outcome of a submission of that coin is unknown;
   - an order of that coin cannot be read, even after the repeated reading of section 3;
   - an order or position of that coin needs reconciliation or manual intervention;
   - an attempt of that coin recorded as failed is found at the exchange;
   - an Order Event of that coin is known but not applied yet;
   - an event arrives for a tranche of that coin whose capital was already released;
   - the first reading after an event of that coin shows a difference on the side of a live order of the bot (an order may fill between two readings).
3. A stopped coin gets no OPEN, no Capital and Limits, no hold and no new order. Its orders at the exchange and its open position keep their monitor, take profit and stop loss. Supervision and reconciliation of that coin continue, and the other coins continue.
4. **Account stop.** Every coin stops new entries in these cases:
   - after a process start or recovery, until the first complete reading;
   - when the account cannot be read completely even after the repeated reading of section 3;
   - when the account shows an order or position that no Order Event explains: a difference on a side where the bot has no live order and sent no create call (this is judged per coin and side: a stopped coin excuses only the sides of its own orders, never its other side; a create call recorded as failed excuses its side, and is looked up again, only for one hour after it was sent, because the exchange rejects a request older than its receive window), a difference that the next reading still shows, or exposure on a symbol that is not in the portfolio;
   - when a durable message cannot be processed because of an integrity conflict (the loop blocks until restart, as before).

   For an unexplained order or position the owner gets a system message that names the coin, the side and the quantities the account shows, once per incident, without exchange error text. Writing it never delays or prevents the stop. Open positions and orders keep their protection. After a start, a recovery or an unreadable account, a complete reading confirms each coin on its own: a matching coin is confirmed, and a differing coin stays stopped. After an order or position that no Order Event explains, the account stays stopped until no such order or position remains.

## 2. How a stopped coin counts against the shared limits

The limits stay shared: the global position cap, the maximum open positions and the daily loss limit.

1. A coin stopped by a problem (section 1.2) counts against the global position cap and the maximum open positions with the larger of what Portfolio has committed for it and its whole allocation, which is its coin allocation and its per-coin position limit. This applies to OPEN, to the grant and to the hold. The allocation is taken from the base of the accounting day; a coin stopped before the day has its base gets its whole allocation as soon as the base is established, before anything can be granted. A coin stopped only by an ordinary event (section 1.1) is counted as in v1.2.19.
2. **Daily loss, owner decision: the worst case.** For a coin stopped by a problem, every open tranche counts against the remaining daily loss as if it had closed at its stop loss: its whole approved quantity (filled part and live entry remainder), because a live remainder may still fill; the loss from its entry price to its stop loss, where a filled part uses its actual entry price; plus entry and exit fees at the taker rate. When the coin is confirmed, the worst case is replaced by what Portfolio has applied, so nothing is counted twice. A tranche whose submission outcome is unknown is included. The values come from the immutable order specification and the tranche ledger, never from a price read now. Other coins get OPEN, a grant or a hold only if the daily loss limit holds even then. This assumed loss only refuses new exposure: it is never posted as a result and never sets the daily loss latch. It assumes that the stop loss works: a price gap through the stop loss, or a coin whose protection is unconfirmed, can lose more.
3. While an Order Event with a realized result is known but not applied, no coin gets OPEN, a grant or a hold. This lasts until the event is applied; all known events are applied at the start of each cycle.
4. Otherwise the daily result of a close is posted and the latch set as in v1.2.19 §1.5.

## 3. A failed reading of the exchange is repeated

1. When the account reading is missing or incomplete, it is repeated up to 3 times in the same cycle, with a short pause between attempts. Only after the last failed attempt does the account count as unreadable (section 1.4).
2. When the lookup of one order returns no answer, it is repeated in the same way. Only after the last attempt does that coin count as unreadable (section 1.2).
3. A repeated reading never repeats a create or cancel call, and the venue limits are not read again: without them the entry waits, as before.

## 4. Late or missing 5-minute data

The data meant here is every input of the frozen conditions of the cycle at that cutoff; today this is the BTC context score. Data counts as missing when the value cannot be computed from complete data of that cutoff: the candle ending at the cutoff has not arrived, a candle inside the window that the value needs is missing, the history is too short, or the computation fails. A missing value never stands for a changed condition. The cutoff of the match always has its data, because the match was evaluated on it.

### 4.1 An entry that was not sent yet

Owner decision of 2026-12-21.

1. After a completed-5m cutoff the bot waits for the data of that cutoff for at least 60 seconds and until it has requested the missing data from the exchange again 3 times; with a slow loop cycle this takes longer. Meanwhile it sends nothing.
2. If the data arrives, the cutoff is checked as before (v1.2.19 §2).
3. If it does not arrive, the cutoff is **deferred**: nothing is sent and the next cutoff is checked. A deferred cutoff is not checked again.
4. Two deferred cutoffs in a row end the entry with `SITUATION_UNAVAILABLE`, as in v1.2.19 §2.4. A checked cutoff in between resets the count.
5. The count of deferred cutoffs in a row is stored with the check and continues across downtime and restarts. Cutoffs that passed while the bot did not run are checked oldest first, each with the same three requests; the 60-second wait has already passed for them.
6. An order is sent only when the latest completed cutoff was checked VALID and no cutoff since the match was INVALID, or UNAVAILABLE for a reason other than missing data. A deferred cutoff in between does not prevent sending.
7. Waiting itself still has no time limit (v1.2.19 §2.5). An entry ends only when it is INVALID, after two deferrals in a row, when its coin is disabled, or on a hard venue limit.

### 4.2 An entry order that is already at the exchange

Owner decision of 2026-12-21: an order that was placed lives by the conditions of its cycle. It is cancelled only when Set finds that those conditions no longer hold. Missing data or a lost connection is not a reason to cancel it.

1. When the data of a cutoff is missing, the pending-order monitor does not evaluate that cutoff and produces no cancel signal. It keeps that cutoff in a stored list of open cutoffs and goes on with the next one, so later cutoffs are never held back.
2. Open cutoffs are requested again in later cycles and checked when their data arrives; then they leave the list. Requests stay bounded: per order and cycle at most three open cutoffs are read and one of them is requested again, and each cutoff is requested again at most 3 times; after that it is only read. The late data must be the complete data of that cutoff, requested for that cutoff; a newer value is never used in its place (SYSTEM_PROTOCOLS P16). The list survives a restart. It ends when the entry remainder ends. A cutoff older than one day leaves the list unchecked and is written to the log; this never cancels the order. When two cutoffs in a row of a placed order are open, the owner gets a system message, once per order.
3. The newest cutoff is still checked ahead of missed ones, as before. A cutoff that shows the conditions no longer hold produces the cancel signal as before.
4. Unavailable evidence for a reason other than missing data keeps its present rule: a frozen condition record or placement identity that is missing or invalid is a fault of the bot's own stored state, not of the market, and still cancels (fail closed).

## 5. Enabled coins are read from the current trading rules

The owner sets the coins of the portfolio by hand in the interface. They are stored in the current trading rules version. The chain reads the enabled coins of that version once at the start of every cycle and uses that answer for every check of the cycle, so disabling a coin works within one cycle (v1.2.19 §3). A coin added in the interface, or a coin that was disabled when the process started and is enabled again, joins the chain after a restart. If the current version cannot be read, the rule of v1.2.19 §3 applies.

## 6. Clauses that this revision narrows

| Clause | Narrowed by |
|---|---|
| `methodology/PORTFOLIO_RULES.md` §§10–11, which v1.2.19 §1.2 kept for account problems | Section 1: only the cases of §1.4 stop the account |
| v1.2.19 §1.2: the listed account problems stop every coin | Section 1 |
| v1.2.19 §1.4 and `methodology/PORTFOLIO_RULES.md` global capital and slot gates: counting of a coin | Section 2.1 |
| v1.2.19 §1.5 and the daily loss gate: only posted results count | Sections 2.2 and 2.3 |
| v1.2.19 §2.2–§2.4: no cutoff is skipped; every cutoff must be VALID; UNAVAILABLE ends the entry | Section 4.1 |
| `methodology/SET.md` Part IV §§12, 12A: missing evidence at a cutoff produces the unavailable cancel signal | Section 4.2, for missing data only |
| SET-R-001 governed condition definition: unavailable → fail-safe cancel | Section 4.2, for missing data only, including a value that cannot be computed |

## 7. Version identities

| Identity | Meaning |
|---|---|
| v1.2.19 | Independent coins and entry check before submission; retained except section 6. |
| v1.2.20 | This revision. |
