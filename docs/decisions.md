# Design decisions

Why the Deal Finder values and ranks deals the way it does. Newest first. Each entry says
what was decided, why (with the numbers that drove it), what was rejected, and how to
revisit it. Code comments point here; change the entry when you change the decision.

---

## 2026-12-23 — Only the Mac sends runs to the Mac; GitHub's cron uses the cloud

**Decision.** The 08:17 and 12:17 UTC cron slots on the Mac runner are gone. `tools/start_on_mac.py` starts the
Mac's run when it is plugged in or its lid is open. One cron slot (16:47 UTC) stays, in the cloud, as a last backup.

**Why.** GitHub can't tell whether the Mac can finish a job. Dec 22, shut and on battery, it woke for ~6 s at a time:
it took the 15:52 UTC job and died in "Find deals", and GitHub gave up on the 19:20 job after 46 min ("not acquired").
Dec 20 died the same way. Dec 23, shut but plugged in, the same scan finished in 21 min with 353 of 401 round trips
priced, so power matters more than the lid.

**Cost.** One start a day: if that run dies because the Mac is shut or unplugged partway, the cloud covers the day
and the Mac doesn't redo it.

**Revisit.** If plugged-in runs with the lid shut start dying, or that one lost start happens often.

---

## 2026-12-22 — The Mac redoes a digest Google throttled in the cloud

**Decision (user's call).** A cron run on the Mac no longer skips when today's digest is marked
`throttled` and was made in the cloud: it scans again and replaces it, at most once a UTC day.

**Why.** Dec 20 and 21 the 16:00 UTC cloud backup published first with 0 of 566 and 2 of 534 round
trips priced (every card on an old fare, nothing emailed). The Mac came online later both days, saw
a digest and skipped. GitHub fires the cron slots hours late (Dec 21: 17:54 and 21:04 UTC), so the
cloud can win even with the Mac awake. Dec 18 and 19, made on the Mac, priced 75% and 90%.

**Cost.** ~340 more seats.aero calls that day (scan ~237, flight details ~50, return legs ~45). The day is
stamped before the scan, so a redo cut short by a closed lid isn't retried. Already-emailed trips are
remembered in the digest, so a redo emails only new ones.

**Also (user's call).** The Mac starts the day's run itself (`tools/start_on_mac.py`) when the lid is first
open after 09:00 UTC, instead of waiting for GitHub's late cron. Not a fixed clock time: it's a laptop.

**Revisit.** If the Mac is rarely open after 16:00 UTC, or the user's own searches run out of calls.

---

## 2026-12-18 — Email margin 1.20× the bar, and 1.10× at the usual fare

**Decision (user's call).** `worth_emailing` now needs `cpp` ≥ 1.20× the bar (`EMAIL_MARGIN`,
was 1.10) and, when the route's usual fare is known, `cpp_at_typical` ≥ 1.10× the bar
(`USUAL_FARE_MARGIN`, was 1.00). Cards that miss stay on the site. `make audit` applies the old
margins to digests before Dec 19 (`WIDER_MARGINS_FROM`).

**Why.** On Dec 18, all 19 new emailed cards from Nov 16 to Dec 16 were re-priced live from the
Mac. Four had fallen under their bar 6–11 days after the email, every one a fare move (each was
priced on a fresh same-day fare with a real round trip). By margin when emailed: under 1.20×, 3 of
5 fell (EWR–KEF and EWR–PUJ JetBlue Y, JFK–AKL Flying Blue PE, all ~1.15×); at 1.20× or more, 1 of
14 fell (JFK–BCN Alaska J, 1.31× today but 1.006× at the usual fare). Replaying the new rule over
those digests withholds all 4 that fell, plus 2 that held (EWR–SDQ JetBlue 1.175×, EWR–IST
Aeroplan 1.127×): 19 → 13 emails.

**Rejected.** *1.20× alone*: misses JFK–BCN. *Usual-fare margin alone*: misses the three ~1.15×
cards, which were at or below their usual fare. *A higher margin only for economy*: catches 2 of 4
(KEF, PUJ), not the Flying Blue PE or BCN. The Oct 19 entry rejected a usual-fare margin because
no fallen card would have been caught by it; JFK–BCN is the first.

**Revisit.** The sample is small (19 cards, 4 fell). Re-price emailed cards live in the weekly audit;
if cards at 1.20–1.30× start falling, or the email goes quiet for weeks, look again.

---

## 2026-11-22 — An award with no round trip yet is judged by its route's other dates

**Decision.** During selection, an award whose own round trip hasn't been looked at must
still clear its bar when its one-way fare is scaled by the median value/one-way ratio of
this run's awards on the same origin, destination and cabin whose round trips have been
(priced, or estimated at 81%). With no such sibling, or a ratio ≥ 1, nothing changes. The
award's own round trip still sets its value once priced.

**Why.** Nov 19–22 the held-miles selection used all 12 rounds: JFK/EWR–KEF economy is $407
one-way on nearly every date (2.40¢, bar 2.08¢) and $190 as half a round trip (0.69¢). Each
date looked like a deal until its own round trip was priced, so dates were priced and dropped
one at a time, and 12 seats.aero lookups went on dates that were then below bar. Nov 21–22
published no held-miles deals at all.

**Rejected.** Valuing every unpriced award at 81% of its one-way fare: that would change
ranking for every route, including ones where the round trip runs above the one-way.
Using the route's *lowest* ratio: one cheap round trip would then rule out the whole route.

---

## 2026-11-16 — A seat count of 0 is trusted only when the trip lookup reports counts

**Decision.** `still_bookable` drops an award for 0 seats only if the program reports seats in
the scan *and* at least one itinerary in its trip-details lookup reports a non-zero count
(`TripInfo.seats_known`). Otherwise 0 means "not reported" and the award is kept.

**Why.** Around Nov 6 the scan began reporting American seat counts (in a 1,000-row JFK/EWR
sample on Nov 16, 619 of 846 business rows had 1–3 seats), which put American among the
programs whose 0 is trusted. But seats.aero's trip details still give 0 on every American
itinerary: 36 of 36 for a JFK–ANU award whose scan row said 3. Every American check since then
came back "gone" (42 of 42 in the logged selection rounds), and no American card was published
after Nov 5 (1–5 a day Oct 9–Nov 5). In held miles alone, Nov 16 spent 18 lookups re-checking
STT/GCM/ANU dates that were all thrown away.

**Rejected.** Dropping the seat check for American by name: the next program to change its
reporting would break the same way. Judging from the scan alone (the old rule) is what failed.

---

## 2026-11-15 — Audit-driven fixes: repeats at the usual fare, email exclusions, hard check cap

From a 7-agent audit of the code, the digest history and the site. Code changes, so the
clean-day count restarts.

**Repeats are judged at the usual fare (user's call).** A trip emailed in the last 60 days
counts as materially better only on the lower of today's CPP and the CPP at the route's usual
fare (`cpp_at_usual` is stored in `reported_routes`; older entries fall back to `cpp`). The same
points on a pricier date is not a better award: JFK–EZE Alaska business was emailed Nov 6, 9
and 14, and Nov 9's 4.25¢ was 3.19¢ at the usual fare. Replay Nov 8–14: re-sends 9 → 7
(JFK–PLS Nov 8, JFK–EZE Nov 9 held back); the other re-sends were better at the usual fare too.

**Cards on an estimated round trip or with unknown taxes are not emailed (user's call).**
`worth_emailing` rejects `rt_unavailable` and `taxes_unknown`; they stay on the site, labeled.
Oct 14–Nov 14: 2 of 98 emailed cards (JFK–CMN Qatar Nov 11, EWR–DEL United Nov 12), both held.

**"Still available" needs a fare fetched this run** (`fare_this_run`: its own date, not
borrowed), and the 7-day gap counts UTC dates. Nov 11–14, 4 of the 7 shown were on fares
borrowed from nearby dates fetched days earlier (EWR–TLV Nov 14 on a Nov 8 fare), while the
subtitle said "re-checked today"; the 168-hour gap often became 8 days.

**The per-card check cap is hard.** Past `MAX_EXPLORE_PER_CARD` checks, an unchecked option
can't lead a card over a checked one. The 0.6 `UNVERIFIED_PENALTY` alone lost to checked
options discounted for mixed cabin (×0.4) or an airport change (×0.5), so each round checked
one more date: EWR–CAI 8 times, 12 rounds with the warning on Nov 13–14. Test: 13 lookups /
12 rounds → 2 / 3. (The note's proposed fix, "mark siblings of a connecting route", was
already in the code.)

**Pricing fixes.** A flight check no longer resets a pooled nearby-date fare to the date's own
higher fare (pools: confirmed nonstop vs. any stops); published cards are pooled again with this
run's fares only (`reconcile_published`). A program swapped in after re-pricing is re-priced
fresh first (it published on old fares). Card pools that tie on points go to a pool with a
stored balance, then the cheaper card points: with no card balances in CI, ten business
programs move from Chase 2.03¢ / WF 2.08¢ to Bilt 1.82¢, which changes some program choices.
An exact-date saved fare may be as old as a nearby date's (`REUSE_TIERS` 3/7/14 days), never
stricter. Award history keeps each route's last price as a baseline when old days are pruned
(5,098 never-changed routes would have vanished ~Mar 22, 2027).

**Audit.** `make audit` follows borrowed fares (the Nov 14 digest reads 14 of 28 cards on an
earlier day's fare, not 10), uses the per-card `emailed` key, checks the 1.10× / 1.5× / max-3
email rules, and `--repeats` counts each run once by `generated_at`.

**Revisit** the usual-fare repeat rule if it holds back a re-send that was genuinely cheaper in
points terms (it can't: ≤90% points still counts).

---

## 2026-11-07 — Remember emailed trips for 60 days, not 14

**Decision.** A route/program/cabin that was emailed is remembered for **60 days**
(`ROUTE_MEMORY_DAYS`, was the 14-day `REPORT_COOLDOWN_DAYS`). Within that time it is emailed
as new again only if materially better (≥15% more CPP or ≤90% of the points, unchanged).
An unimproved trip comes back only in "Still available" (1.5× its bar, at most weekly,
unchanged). The per-award `reported` keys still use 14 days. On Nov 7 the committed
digest's `reported_routes` was refilled from git history (37 → 145 trips, back to Sep 24),
because each run had dropped entries older than 14 days. `tools/audit_digest.py --repeats`
now reads 60 days of digests (it read 10, so it missed all of these) and counts materially
better re-sends apart.

**Why.** Oct 26–Nov 7: 18 of 37 emailed cards were trips emailed 14–26 days earlier, none
materially better. JFK–EZE Alaska premium economy 32,500 pts at 4.09¢: emailed Oct 19,
"Still available" Oct 27, "new" Nov 2. EWR–ATH Emirates: 5.51¢ Oct 20, then "new" at 3.31¢
Nov 3. Since Oct 21 departures are 30+ days out, so the same far-out awards stay listed for
weeks and a 14-day memory re-emails them every two weeks. Replay of Oct 26–Nov 7 (the replay
of the old rule matched what was sent: 37 cards, 20 re-sent trips, 9 "Still available"):
with 30, 60, 90 or 365 days, 19 cards emailed, 2 re-sent trips (both materially better:
JFK–LHR Alaska 1.19×, JFK–PRG Flying Blue 1.19×), "Still available" 15, emails on 10 of
13 days instead of 13.

**Rejected.** 30 days: the replay can't tell the windows apart, but the observed re-sends
came at 14–26 days and the same awards stay listed for months, so 30 days would re-send
them in another two weeks. No expiry at all: a trip from months ago is reasonably new
again. "Still available" once per email instead of weekly: 12 vs 15 over the replay; kept
the user's weekly rule.

**Revisit** if `--repeats` shows re-sends just after 60 days, or the user finds the same
deal in "Still available" too often (it can now show weekly for up to 60 days).

---

## 2026-10-23 — Show exceptional earlier deals again, in their own section

**Decision.** The email gets a last section, "🔁 Still available from earlier emails"
(`pick_still_available`). It lists up to 3 cards (`STILL_AVAILABLE_MAX`) that were emailed
before and are still on today's list, re-checked today, and still pass every email rule
(`worth_emailing`) at **1.5× their bar** or better (`STILL_AVAILABLE_MULTIPLE`). The best go
first. A card goes in only if it was last emailed, or last shown here, **7+ days** ago
(`STILL_AVAILABLE_GAP_DAYS`), so each one shows at most once a week. The section only goes
out with an email that has at least one new deal, so there's never a reminders-only email.
It doesn't change `reported_routes`: the repeat rule works as before (14 days then; 60 days since Nov 7, `ROUTE_MEMORY_DAYS`). The digest
records `still_available_shown` and marks those cards `reminded`; `make audit` shows them
as `AGAIN` and `make audit-live` re-prices them.

**Why.** The user (Oct 23): "Should we recycle old listings in emails that are exceptionally
good if they're still there?" That day 1 card was emailed, and 16 of the 29 site cards were
held back as repeats. 6 of those were at 1.5× their bar or better (JFK–LHR Virgin premium
economy 10,500 points at 2.15×, JFK–PTY Flying Blue business 23,500 at 1.73×). One email is
easy to miss, and the inbox never says a deal is still bookable. Replay over Oct 15–23:
6 cards shown again in 9 emails, 0–2 per email (Oct 23 would have shown EWR–JNB United
premium economy 55k, 1.60×, first emailed Oct 16).

**Rejected.** Dropping the 14-day repeat rule: before Oct 5, 49% of emailed cards repeated
a trip already sent, and they read as new deals. A separate weekly email: one more thing to
read. A lower 1.25× multiple: it would fill the section daily with ordinary deals.

**Watch.** `make audit`'s `still available:` line. If the section is the same 3 cards every
week, lengthen the gap. The "no repeat emails" test in the 5-clean-days goal now means
"no repeats outside this section."

---

## 2026-10-21 — Only departures 30+ days out

**Decision.** `scan_config.json` `min_days_out` 3 → 30. The daily scan (and the roadmap
preview, which reads the same config) asks seats.aero only for departures 30–330 days out, so
close-in dates leave the email, the site and the watchlist. Flight Search and the return-leg
scan pass their own dates and are unaffected.

**Why.** The user (Oct 21): "I can't recall a time when I booked an international flight a
week out"; a month or more is realistic. Oct 6–21, of 83 emailed cards 11 left within 7 days,
22 within 14, 28 within 21 and 35 within 30 (42%). The 30-day cutoff also covers 3 of the 5
emailed cards that fell below their bar a day later (JFK–NRT 18 days out, JFK–PUJ 24 and 22):
close-in fares swing. The scan's call count doesn't depend on the window, and the selection
slots and Google lookups close-in dates used now go to later dates.

**Rejected.** 14 days (27% of emails, none of the 5 that fell) and 21 days (34%, 1 of 5); the
user chose 30. Filtering only the email: close-in cards would still take shortlist slots and
lookups for trips the user won't book.

**Watch.** The email count may dip for a few days; `make audit`'s card count shows it. Fare-model
training and `award_history` no longer see close-in dates, which is fine as long as nothing
is scored there.

**Revert:** set `min_days_out` back to 3 (and update `test_daily_scan_skips_departures_under_30_days_out`).

---

## 2026-10-19 — Email a deal only if it also clears its bar at the route's usual fare

**Decision.** Each card now carries `cpp_at_typical`: its CPP at the lower of today's fare and
the route's usual fare (`Scored.typical_fare`, the fare model's median, known only when it has
3+ real fares on that route and cabin). `worth_emailing` requires `cpp_at_typical` ≥ the bar.
The 10% `EMAIL_MARGIN` still applies to today's fare only. With no usual fare known, today's
fare decides, as before. Cards that fail stay on the site with a note ("At this route's usual
$X fare it's Y¢/pt, under the bar: only worth it if you must fly this date"). Email and site
cards show the usual-fare CPP whenever today's fare is above the usual one. The card's
headline CPP and the bar itself are unchanged.

**Why.** The user (Oct 19) noticed deals looking great because the cash fare that day was
expensive; a flexible traveler would pay cash on another date. Replay of all 67 emailed cards
Oct 6–19: 11 were under the bar at the usual fare. That includes 3 of the 5 that fell below the
bar at the next day's fares (JFK–NRT Oct 9, JFK–GCM Oct 13, JFK–PUJ Oct 16). The other 2 can't
be caught this way: EWR–HKG's fare was already below usual, and JFK–PUJ Oct 18 was the
old-fare bug fixed that day. The 8 others "held" at the next day's fares, but mostly because the
fare stayed high (EWR–LIM business 2.47¢ on $1,518; usual $861 → 1.38¢).

**Rejected.** *Average of today's and the usual fare*: withheld 4 and caught 2 of the 3 (missed
JFK–NRT, the clearest spike, $3,540 vs $2,895). *Requiring the 10% margin at the usual fare
too*: holds back more cards for no fall it would have caught. *Ranking or the bar on the usual
fare*: ranking already caps spikes at 1.25× (2026-10-05), and the CPP shown should stay the real
one for anyone who must fly that date.

**Watch.** The usual fare can be wrong: for EWR–NRT premium economy the model says $1,200, but
on Oct 19 every date sampled Nov–Jan was $1,300–1,670 one-way (≤1 stop). A too-low usual fare
withholds a good deal from the email. `make audit` prints `usual fare: N card(s) under the bar
at the route's usual fare, not emailed`. For two weeks, check those against live fares on other
dates. If they're often fine, the fare model's medians need work before this rule stays.

**Revert:** `git revert` the commit titled "Email only deals that clear the bar at the usual fare".

---

## 2026-10-18 — Audit flags cards priced on an earlier day's fare (and two rules held back)

**Decision.** `make audit` now checks each published card's exact-date fare in the
`cash_quotes.json` committed with the digest. A card whose fare was fetched more than 6 hours
before the run (`OLD_FARE_HOURS` in `tools/audit_digest.py`) is marked `OLD FARE (date)` if it was
emailed (counts as a problem) or `old fare (date)` if it's site-only (shown, not counted:
the fresh re-price keeps a saved fare when Google's answer comes back empty). A summary line
reads `fares: N of M published card(s) on an earlier day's fare`. Audit-only: the daily run,
the email and the site are unchanged.

**Why.** It turns the check of the fix above into a routine one instead of a manual one.
Replayed: Oct 17 had 15 of 30 published cards on an old fare; Oct 18 had 10 of 32, including
3 of the 6 emailed (JFK–PUJ from Oct 16, JFK–HND from Oct 17, JFK–PTY from Oct 13). From Oct 19 the
emailed count should be 0 and the total near 0.

**Revert:** `git revert` the commit titled "Audit: flag cards priced on an earlier day's fare".
It touches only `tools/audit_digest.py`, one test in `test_deal_finder.py`, this entry and CLAUDE.md.

**Held back, with the data, for later:**
- *Minimum dollar cushion for emailing.* The cushion is how far the fare can fall before the
  card drops below its bar: (CPP − bar) × points. Oct 6–18, cards under $100 of cushion: 9 emailed,
  3 fell (JFK–GCM, JFK–PUJ ×2); $100 or more: 54 emailed, 2 fell (NRT, HKG, both under the 10%
  margin that `EMAIL_MARGIN` now withholds). Cheap Caribbean economy fares move ~$75 a day. Not
  shipped because today's fall is fully explained by the old fare (fixed above), and testing two
  changes at once would hide which one worked. **Ship it** (≈"email only if cushion ≥ $100") if
  a card with an old-fare-free audit still falls with under $100 of cushion.
- *Minimum lead time for emailing.* 8 emailed cards left within 8 days (MAD, IST, CMN, PMO 3–4 days
  out); none fell, and some were among the best values (CMN 3.44¢). No data for it; it's a
  question of whether the user can travel on short notice. Ask before adding one. (Superseded 2026-10-21: 30 days.)

---

## 2026-10-18 — Don't email long itineraries

**Decision.** A card flagged `slow` (the trip takes more than ~5–6 h longer than flying the
distance nonstop; see `Scored.slow`) is not emailed (`worth_emailing`). It stays on the site with
its "Long itinerary" label, and keeps the 25% ranking and within-card discount.

**Why.** Oct 6–18, 27 of 63 emailed cards were slow; 12 had roughly 10+ hours on the ground
(EWR–PVG Aeroplan via Delhi, 44.8 h; EWR–CMN United via Geneva and Frankfurt, 25.8 h). The 25%
discount only reorders the top list; it never kept a slow card that cleared its bar out of the
email. The user: no savings are worth a 15-hour layover.

**Rejected.** Only skipping ~8 h+ layovers (would have cut 13 of 63), or a harsher ranking
discount alone. The user chose the strictest option.

**Revisit** if the email gets too thin, or a faster option on the same card is being missed
because a slow award leads it (the within-card discount is still 25%).

---

## 2026-10-18 — Published cards carry a fare from this run

**Decision.** Before publishing, each card is re-priced on its exact date unless its saved quote
is at most 6 hours old (`FRESH_QUOTE_MAX_AGE_DAYS`), i.e. from this run. An empty answer to that
lookup keeps the card's existing fare and doesn't overwrite the saved quote.

**Why.** The "fresh re-pricing" step reused any exact-date quote within the normal reuse limits
(these follow `REUSE_TIERS` in `cash_quotes.py`: 3 days for trips ≤45 days out, 7 for ≤120, 14 beyond). Oct 7–18, 10–22 of ~30 published cards a day carried an
earlier day's fare. Oct 18 emailed JFK–PUJ JetBlue 5,000 at Oct 16's $229 (3.47¢); Google said
$154 (1.97¢, bar 2.08) twenty minutes after the run. Costs ~10–20 extra lookups a run.

**Revisit** if run time nears the job timeout (30 minutes then, 40 since Nov 15), or throttled days leave many cards on an
old fare (count "unavailable" in the `Fresh re-pricing` log line).

---

## 2026-10-13 — Email a deal only when it clears its bar by 10%

**Decision.** A card is emailed only if its CPP is at least `EMAIL_MARGIN` (1.10) × its bar
(the watchlist bar for watchlist cards). Thinner cards are still listed on the site, and are
not recorded as sent, so the same trip can be emailed later once its margin grows. The
repeat rule (15% more CPP or 10% fewer points) is unchanged.

**Why.** Re-pricing emailed cards at the next day's fares, Oct 6–13: 3 fell below their bar
(JFK–NRT Flying Blue, 9% over when emailed; EWR–HKG Aeroplan, 7%; JFK–GCM American, 3%).
All 3 had cleared the bar by under 10%; none of the cards with a 10%+ margin fell. The rule
would have held back 8 cards in those 8 days, the 3 that fell plus 5 that held (JFK–SJU and
JFK–SXM JetBlue, EWR–RAK United premium economy, JFK–DEL Aeroplan, JFK–BGI Alaska).

**Rejected.** "Below the bar at the route's typical fare": it would have held back 7 cards,
2 of which fell, and it misses EWR–HKG (fare below typical). Requiring both conditions held back 3, 2 of which fell, but
also missed HKG. Raising the bars themselves would hide these deals from the site too.

**Revisit** after ~2 weeks: count withheld cards that would have held vs. emailed cards that
still fell. If thin cards hold far more often than 5 in 8, lower the margin; if a 10%+ card
falls on a fare move, look at the fare relative to typical before raising it.

---

## 2026-10-05 — Rank on a capped fare; show the real CPP

**Decision.** For *ranking* only, a deal is valued at the lower of today's cash fare and
`FARE_SPIKE_CAP` (1.25) × the route's typical fare (`Scored.rank_cash`). The CPP on the card,
the "$ better" figure and the bar a deal must clear all keep using the real fare. When the
cap applies, the card says so: *"today's fare is 1.6x what this route usually costs (ranked as
if it were $3,454)"*. The subject line headlines the biggest deal by ranked value.

**Why.** A great CPP can come from a cheap award or from an expensive fare. Close to
departure it is often the second: across 151 cards emailed Sep 27 – Oct 5, fares within 14
days of departure ran a median 1.29× the route's typical fare, and 38% were over 1.4×.
EWR→ATH on Emirates led the list at 5.77¢ on a $3,840 fare that is usually $2,260, four days
out. If you were flying that day anyway the saving is real, which is why the deal is kept and
its CPP shown — but it isn't the bargain its rank implied.

**Scope.**
- "Typical fare" is the fare model's estimate for the route and cabin (`fare_model`), used only
  when it is built from ≥ `MIN_ROUTE_FARES_FOR_CAP` (3) real fares on that exact route+cabin.
  Distance-based guesses for unseen routes, and thin premium-economy data, can be off by 30%+
  (an Iceland premium-economy fare read as "2.6× typical" was model error), so no cap there.
- Applies to ranking between cards (`rank_value`, top-list and watchlist order) and to which
  date/program leads a card (`choice_value`). Two dates that both hit the cap tie; the tie goes
  to the less inflated fare, so a card shows the date that's good at a normal price.
- It is a cap, not a penalty: a spiking date still beats a date whose fare is below the cap.

**Effect when introduced.** Replayed over Sep 30 – Oct 5: 20 of 95 top-list cards capped.
EWR→ATH 1.7–1.8× moved #1 → #4; EWR→TLV 1.4× #2 → #6–8; JFK→VIE 1.6× #3 → #9. EWR→VIE stayed
#1 capped — still the best deal at a normal fare.

**Rejected.**
- *Discard or penalise spikes.* The saving is real for someone flying that date; hiding it
  throws away information. A cap only removes the part of the value that came from the spike.
- *Rank by total points spent.* A different question ("how big a dent in my balance"); a mild
  points preference could be added later on top, but it doesn't address last-minute fares.
- *Lead time as a proxy.* Spikes also happen months out (46–120 days: 25% of cards over 1.4×,
  peak dates); comparing with the route's own typical fare catches both.

**Revisit if** the fare model's route coverage changes a lot, or audits show capped deals the
user would have wanted higher. Knobs: `FARE_SPIKE_CAP`, `MIN_ROUTE_FARES_FOR_CAP`
(`deal_finder.py`).

---

## 2026-10-05 — Don't re-email the same trip because its date changed

**Decision.** Email history is also kept per program + airports + cabin (`reported_routes`).
Within the 14-day cooldown a trip is emailed again only if it is materially better: ≥15% more
CPP or ≤90% of the points. The site still lists everything, marking repeats "Sent before".

**Why.** Sep 27 – Oct 4, 74 of 152 emailed cards repeated a trip already emailed (JFK→ANU on
American went out on 5 different days); the old key included the date and points. Replayed:
86 of 152 would have gone out, and the 8 repeats kept were real improvements.

---

## 2026-10-02 — Cap how many options each card checks

**Decision.** After `MAX_EXPLORE_PER_CARD` (2) awards on a card have been checked on
seats.aero, its unchecked options carry the unverified discount when choosing the leader.

**Why.** Checking only ever reveals flaws (stops, detours), so an unchecked option always
looked slightly better than the one just checked; each check promoted the next. Runs spent
117–155 lookups and ran out of rounds. A test with 4 cards × 6 options reproduced it (24
lookups, 7 rounds, same 4 awards published); capped: 8 lookups, 3 rounds. Two earlier
attempts (0ec75fb, 7c7b74f) treated symptoms without a reproducing test and didn't hold.

---

## 2026-09-29 — Prefer a nonstop within a card

**Decision.** Which date/program leads a card is chosen by `choice_value`: value after the
quality discounts, and a confirmed connection must be worth 15% more than a nonstop
(`CONNECTION_MARGIN`).

**Why.** Money alone let EWR→VIE lead with a Kraków connection over the still-bookable Austrian
nonstop on an $18 difference.

---

## 2026-09-28 — Choose between programs by the points you'd actually spend

**Decision.** Within a card, options are compared on value minus what you'd give up: held miles
at that program's usual value plus card points to transfer (bonuses applied) at the card's
typical value (`funding.opportunity_cost_usd`). Between cards, ranking still uses each program's
own baseline.

**Why.** EWR→VIE showed United 88,000 (83,000 Chase) over Aeroplan 75,000 (63,000 Chase with the
bonus) only because United miles have a lower "usual value".

---

## 2026-09-27 — Never value an award at the full one-way fare

**Decision.** A deal is valued at the lower of the one-way fare and half a round trip. If no
round trip can be priced, it is valued at 81% of the one-way fare (`RT_HALF_ESTIMATE_RATIO`,
the median over 210 deals where both were priced), flagged, ranked down, and the email warns
when more than 30% of deals rely on the estimate.

**Why.** Google returned no round-trip fare for 40 of 48 checks one morning; every deal was then
valued on its one-way fare, the subject quoted Cape Town at 6.2¢ (really 3.6¢), and six deals
cleared bars they would have missed.
