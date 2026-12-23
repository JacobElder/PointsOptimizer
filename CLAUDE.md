# PointsOptimizer — notes for Claude

Personal award-travel tool. A daily GitHub Actions run (`deal_finder.py`) scans seats.aero,
prices awards against Google Flights cash fares, picks standout deals and emails a digest;
`deal_digest.json` is committed and shown on the Streamlit site. `README.md` explains how
everything works — read it before changing scoring. `docs/decisions.md` records why the
valuation and ranking rules are what they are — add an entry when you change one. `TODO.md`
lists open items.

## The daily routine: run → audit → fix → repeat

The user asks "check the digest" / "did it run today? audit and review" most days. Do this:

1. **Did it run?** `gh run list --repo JacobElder/PointsOptimizer --workflow "Deal Finder" -L 6`
   then `git pull --ff-only`. Runs are started in layers (see "How the run is started");
   later layers stop at "Today's digest already exists" — that is correct, not a failure.
   If nothing ran by ~16:30 UTC, find which layer failed before starting one by hand.
2. **Read the run log's key lines** (replace RUN_ID):
   ```
   gh run view RUN_ID --repo JacobElder/PointsOptimizer --log | cut -f3 \
     | sed -E 's/^[0-9T:.-]+Z //' | grep -E "^Scan:|^Pricing|Selection|settle|warning|^Round-trip|^Fresh re-pricing|^Switched|^Return legs|retries|failed for|^Google lookups|^Paused"
   ```
   Healthy: no `::warning`; `Selection: … settled in ≤12 round(s)` everywhere; flight
   lookups ~50–80 total (Oct; 95–129 on recent days — the per-phase flight-lookup lines added
   Nov 15 show where they go; cap 260); round-trip checks mostly priced (>90%); `no_fare` single digits;
   scan `failed`/`aborted` empty. Compare with the previous 2–3 days, not absolutes.
3. **Audit the digest:** `make audit` (offline: card math, bars, unverified, estimated round
   trips, `OLD FARE` = an emailed card priced on an earlier day's fare; the `fares:` line counts
   all published cards on one, expected ~0 from Oct 19) then `make audit-live` (re-prices emailed cards against today's Google fares; free,
   ~2 min). For a past day: `.venv/bin/python tools/audit_digest.py <git-rev> [--live]`.
   Repeat emails: `tools/audit_digest.py --repeats`. The `google:` line shows how many Google
   lookups got a fare; `THROTTLED` (>30% one-way empty or <70% round trips priced) means deals
   were likely missed, and the email said so. Not a card problem; compare with recent days.
4. **Fix what's wrong** — see "How to fix" — then push, and tell the user plainly what ran,
   what you checked, what was wrong, what you changed, and what to watch tomorrow.

A deal falling below its bar a day later at live fares is usually the fare moving, not a bug —
say so, but look for a pattern (same route every day, borderline margins).

## How to fix (lessons from this project)

- **Write a failing test that reproduces the bug first, and confirm it fails without the fix.**
  Two fixes for selection churn (0ec75fb, 7c7b74f) were guesses that didn't work; the third
  (d10106b) came with a reproducing test and did. A test whose bound is computed from the
  constant you're changing proves nothing — use a literal.
- Measure on real data before and after (the digest history in git is the dataset:
  `git log -- deal_digest.json`). Replay a rule over past digests before shipping it.
- `make test` (pytest via `.venv`; warnings are errors). Never use the base Anaconda python
  (protobuf clash with fast-flights).
- Commit messages explain the why with the numbers that found it (see `git log`). End with
  the Co-Authored-By / Claude-Session lines the harness gives you. Push to `main` when tests
  pass; the user has asked for changes to be pushed.
- Don't run `make find` / a full scan to test: one scan is ~240 of the 1,000 seats.aero calls a
  day shared with the user's own searches, and it re-emails. Use the digest and the fakes in
  `test_run_end_to_end.py`. `make audit-live` uses only Google (free) — fine to run.

## How the run is started (GitHub's scheduler drops runs since late Aug 2026)

1. The user's MacBook starts it: launchd job `com.jacobelder.pointsoptimizer.start` runs `tools/start_on_mac.py`
   every 10 min and dispatches the run (`backup=true runner=mac`) once a UTC day, the first time after 09:00 UTC
   that the Mac is plugged in or its lid is open. Log `~/Library/Logs/pointsoptimizer-start.log`; stop it with
   `launchctl bootout gui/$(id -u)/com.jacobelder.pointsoptimizer.start`. The run uses the self-hosted runner
   `pointsoptimizer-mac` (`~/actions-runner`, launchd service), because Google throttles the cloud runner. Status:
   `gh api repos/JacobElder/PointsOptimizer/actions/runners`; restart: `cd ~/actions-runner && ./svc.sh stop && ./svc.sh start`.
   Repo variable `MAC_RUNNER=off` sends these runs to the cloud. **Never route cron to the Mac**: shut and on
   battery it accepts jobs it can't finish (Dec 20 and 22). Outside PRs need the user's approval to run any workflow
   (`all_external_contributors`, set Dec 18) — keep it: the repo is public and the runner is the user's Mac.
2. cron-job.org (user's account) → `workflow_dispatch` with `backup=true`, daily 10:00 America/New_York,
   fine-grained token. **Inactive: it has never fired on schedule** (only the hand-clicked Oct 6 test);
   treat this layer as missing until the user fixes or deletes it (TODO.md).
3. Claude routine `trig_01EkoS6ACSSFEpBo7wY5qCUq` at 16:00 UTC: pushes a line to
   `.github/run-request`, which starts the workflow via a push trigger. Inspect with the
   RemoteTrigger tool (`list_runs`, `get_run_log`). It has no connectors on purpose — if you
   recreate it, clear them (create attaches all of the user's connectors by default).
4. Cron slot 16:47 UTC, in the cloud, in case the routine didn't push. Often hours late, sometimes never.

Every layer except a plain manual run skips if today's `deal_digest.json` exists (`tools/already_ran.py`).
Exception (Dec 22): a run the Mac starts redoes a digest marked `throttled` that the cloud made, at most once a UTC
day (~340 more seats.aero calls; stamp in `~/actions-runner/_work/last_redo`), so a day can have two digest commits.
The digest's `runner` field says where it was made. "Today" is the
**UTC** date: anything started after 8 PM Eastern counts as the next day's run (a cron-job.org
test at 9:53 PM ET on Oct 6 produced Oct 7's batch that night; the next day's layers then skipped).

A run **cancelled** with no steps executed is GitHub, not the code: check the job's annotations
(`gh api repos/JacobElder/PointsOptimizer/check-runs/<job-id>/annotations`) for "The job was not
acquired by Runner" and githubstatus.com for an Actions incident. It only matters if no other
layer produced that day's digest. Workflows are pinned to `ubuntu-24.04` (see TODO.md).

## Things that are easy to get wrong

- seats.aero `direct` means "one flight number", not nonstop, and isn't reliable even then
  (Ethiopian EWR–JNB, two numbers and two stops, is flagged direct). Stops come from the
  flight details (`award_trips`). American's trip details report 0 seats on every itinerary
  ("unknown") even though its scan rows report counts since ~Nov 6; a 0 is trusted only when the
  lookup reports a count somewhere (`seats_known`, Nov 16).
- seats.aero taxes are in cents. Gulf carriers quote taxes in AED/QAR/SAR (FX fallback).
- A deal is valued at the lower of the one-way fare and half a round trip. When no round
  trip can be priced it's valued at 81% of the one-way (`RT_HALF_ESTIMATE_RATIO`) — never at
  the full one-way.
- Within a card, the leading date/program is chosen by `choice_value` (points you'd actually
  spend via `funding.opportunity_cost_usd`, quality discounts, 15% nonstop preference,
  exploration capped per card). Between cards, ranking uses `rank_value`.
- Ranking uses `rank_cash` (today's fare capped at 1.25× the route's typical fare); the card's
  CPP and the bar use the real fare. Don't "fix" the mismatch — it's deliberate.
- Email repeats are suppressed per route/program/cabin (`reported_routes`, remembered 60 days, `ROUTE_MEMORY_DAYS`,
  Nov 7; was 14) unless ≥15% more CPP or ≤90% of the points. A card is emailed only at ≥1.20× its bar (`EMAIL_MARGIN`; 1.10 until Dec 18), at ≥1.10× its bar at the route's usual
  fare (`cpp_at_typical`, user's call Oct 19), and if not `slow` (long itinerary; user's call Oct 18) —
  see `worth_emailing`. Cards held back stay on the site. Up to 3 earlier deals at ≥1.5× their bar, emailed 7+ days ago, come back in a
  last "🔁 Still available" section (`pick_still_available`, Oct 23); `make audit` marks them `AGAIN`. They aren't repeats.
- Cash fares: fast-flights (free Google Flights) is the only source; SerpApi was removed
  Oct 12 2026 at the user's request. Google sometimes throttles the Actions runner (empty
  results) — the pauses after empty answers, round-trip retry and estimate exist for that.
- Saved fares are reused for up to 14 days; reuse counts dip when an old batch ages out.
- `transfer_bonuses.json`: set `checked` whenever you check bonuses, even if nothing changed.
  Claude routine `trig_01Un3SpQQTYb5j7Ys4gW19qs` (Mondays 14:00 UTC, no connectors) checks roame.travel +
  point.me and opens a PR from a `claude/transfer-bonuses-<date>` branch; the user merges it. Debug with
  RemoteTrigger `list_runs` / `get_run_log`. First PR (#1) merged Oct 12 2026. On Oct 12 the user set the
  routines' environment (env_019guvaADMYYQRYcGqGPpuRX, renamed "Default_v2") to Custom network access:
  the default list plus roame.travel, point.me, upgradedpoints.com, awardtravelfinder.com,
  onemileatatime.com, frequentmiler.com. Before that, the sandbox got DNS errors for those sites; WebSearch
  (2 agreeing sites) is the fallback if they're blocked again. In the sandbox
  `gh pr create` fails (GraphQL is blocked) — PRs go through `gh api .../pulls`.
- Public repo: never commit balances or secrets. Wording: say "per-run lookup limit", never
  "budget", for Google lookups (the user reads budget as money).

## Talking to the user

Plain language, lead with the answer: did it run, are the deals right, what you fixed.
Name deals worth a look with route, program, points and live ¢/pt. Be honest about your own
earlier mistakes. Remind them of open items only when relevant (GIST_TOKEN is a parked TODO the user
rarely needs; don't nag about it): deleting the old
paused "seats.aero Deal Radar" routine at claude.ai/code/routines (its Gmail connector was
removed Oct 12), deleting SERPAPI_KEY from the Streamlit Cloud secrets.

## Where things stand (update this section as it changes)

- **Goal:** call the system finished after 5 consecutive clean runs — email arrives with no one
  stepping in, every emailed deal verified and still above its bar at live fares, no repeat
  emails (outside the labeled "Still available" section), no code fixes needed — then switch to a
  weekly `make audit-live`.
- **Goal met Nov 28 2026** (5 clean days Nov 24–28; 12 by Dec 5, see docs/run-log.md). From here a weekly
  audit of the past week's batches is enough (`make audit`, `--repeats`, `--live` on emailed days) unless
  the user asks for more. Code changes still restart the count. Claude routine `trig_013bccTE2nRv6sWPNpvNnmwS`
  (Mondays 18:00 UTC, no connectors, created Dec 5) does it and opens a GitHub issue "Weekly audit …: OK | N
  problem(s)"; it changes no files. Debug with RemoteTrigger `list_runs` / `get_run_log`.
- **Watch (weekly):**
  - Google throttling: 7 of 12 days Nov 26–Dec 4, then 10 of 12 Dec 6–17 (Dec 17: 0% of round trips).
    Not time of day. Daily runs moved to the Mac runner Dec 18 (user's call). Check which runner made each
    day's digest (`gh run view ID --json jobs --jq '.jobs[].runnerName'`) and compare `google:` lines Mac vs
    cloud. If the Mac is often shut and unplugged all day, the cloud backup still throttles; residential proxy is the
    parked next option. Dec 20–21: cloud 0% both days while the Mac was shut; the redo above is the answer —
    check that it fires (log: "making it again on the Mac") and what it emails.
  - Transfer-bonus PRs from the Monday routine need the user (or Claude, when asked) to merge them; until one
    merges the run warns "checked N days ago". #7 merged and #6 closed Dec 5 (Chase → Virgin Atlantic 40% to Dec 30).
  - Held miles publishes 1–3 a day; KEF JetBlue economy stays held back by the route round-trip rule (correct).
- **cron-job.org layer has never fired** on schedule (since Oct 6) — treat it as missing; the
  Mac starter and the Claude routine produce the digest.
- **One-off local searches** (e.g. the Oct 7 SE Asia search via `award_scanner.scan` +
  `price_promising`) write live quotes into `cash_quotes.json`; `git checkout -- cash_quotes.json`
  before `git pull` or the pull aborts.
- **Local balances** live only in gitignored `balances.json` (Mac) and the `PROGRAM_BALANCES`
  secret; airline miles in gitignored `program_balances.json`. A test wiped `balances.json` Sep 26–Oct 5
  (restored Oct 6). Never copy figures into any tracked file.
- **Ideas parked until the data asks for them:** more fresh Google fares per run; a mild preference
  for fewer total points. See `docs/decisions.md` for decisions already made.
- Day-by-day history: docs/run-log.md; rule rationale and tallies: docs/decisions.md.
