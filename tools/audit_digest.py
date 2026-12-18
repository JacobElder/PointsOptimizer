"""Audit one Deal Finder digest: the daily "check the digest" routine (see CLAUDE.md).

    .venv/bin/python tools/audit_digest.py            # today's digest (HEAD), offline checks
    .venv/bin/python tools/audit_digest.py --live     # + live Google Flights re-price (free, ~2 min)
    .venv/bin/python tools/audit_digest.py 4ceef5c    # a past digest, by git revision
    .venv/bin/python tools/audit_digest.py --repeats  # repeat-email history over the last 10 digests

Offline checks need no network: card math (CPP and "$ better" recomputed from the
card's own numbers), every card clears its bar, nothing unverified or valued on the
estimated round trip, scan failures, verification cost, and Google coverage (THROTTLED
when enough lookups came back empty that deals were likely missed). --live re-prices each NEW card
(what was emailed) against today's one-way and round-trip fares, using the same
"cheapest of one-way and half a round trip" rule as the run. It never calls seats.aero,
so it doesn't touch the 1,000/day quota.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import date, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def load(rev: str) -> dict:
    out = subprocess.run(["git", "show", f"{rev}:deal_digest.json"], capture_output=True, text=True,
                         cwd=ROOT, check=True).stdout
    return json.loads(out)


def cards(d: dict) -> list[tuple[str, dict]]:
    return ([("held", x) for x in d.get("held_miles", [])]
            + [("watch", y) for g in d.get("watchlist", []) for y in g.get("deals", [])]
            + [("top", x) for x in d.get("top", [])])


def load_quotes(rev: str) -> list[dict]:
    """cash_quotes.json as committed with the digest (the run commits both together)."""
    out = subprocess.run(["git", "show", f"{rev}:cash_quotes.json"], capture_output=True, text=True, cwd=ROOT)
    return json.loads(out.stdout).get("quotes", []) if out.returncode == 0 else []


# Added Oct 18 2026 (see docs/decisions.md): JFK-PUJ was emailed on a fare saved two days
# earlier. Same 6 h as deal_finder.FRESH_QUOTE_MAX_AGE_DAYS, written out so the check
# doesn't move if that constant does.
OLD_FARE_HOURS = 6


# Added Nov 15 2026: Nov 14's "Still available" EWR-TLV (Mar 4) was priced on Mar 8's fare,
# fetched Nov 8; the Mar 4 lookup had come back empty that day, so the exact-date check saw
# nothing and the offline audit was clean. Same 14 days as cash_quotes' widest reuse window.
BORROW_WINDOW_DAYS = 14


def old_fare(x: dict, quotes: list[dict], generated_at: str) -> str | None:
    """When the card's one-way fare was fetched, if earlier than this run (6 h).

    Exact-date card: the date of that quote. If the only quote for the date is an empty
    answer from this run, the card kept an older saved fare that the empty answer overwrote. Borrowed
    fare (`cash_is_approx`): the nearby-date quote it came from, matched by price.
    None when the fare is from this run or the quote it came from can't be found."""
    from deal_finder import price_cabin
    from datetime import datetime
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    run = datetime.strptime(generated_at, fmt)
    cab = price_cabin(x["cabin"])

    def is_old(q: dict) -> bool:
        return (run - datetime.strptime(q["fetched_at"], fmt)).total_seconds() > OLD_FARE_HOURS * 3600

    same = [q for q in quotes if (q["origin"], q["dest"], q["cabin"]) == (x["origin"], x["dest"], cab)]
    if x.get("cash_is_approx"):
        day = date.fromisoformat(x["date"])
        fare = x.get("one_way_cash") or x["cash_price"]
        near = [q for q in same if q.get("price_usd") is not None and q["date"] != x["date"]
                and abs((date.fromisoformat(q["date"]) - day).days) <= BORROW_WINDOW_DAYS]
        if not near:
            return None
        src = min(near, key=lambda q: (round(abs(q["price_usd"] - fare)),
                                       abs((date.fromisoformat(q["date"]) - day).days)))
        return f"{src['fetched_at'][:10]}, borrowed from {src['date']}" if is_old(src) else None
    exact = [q for q in same if q["date"] == x["date"]]
    for q in exact:
        if q.get("price_usd") is not None:
            return q["fetched_at"][:10] if is_old(q) else None
    # An empty answer from this run replaced the saved fare the card still uses.
    if x.get("one_way_cash") is not None and any(not is_old(q) for q in exact):
        return "earlier, exact date now empty"
    return None


def bar_of(x: dict) -> float:
    return x.get("watch_bar") or x["great_floor"]


def google_line(d: dict) -> str:
    """Google coverage, with THROTTLED when deals were likely missed (not counted as a
    card problem: values stay honest, the list is just less complete)."""
    import deal_finder as df
    cov = d.get("google_coverage")
    if not cov:  # digests before Oct 15 2026 only kept the one-way counts
        cov = {k: v for k, v in df.google_coverage(d.get("pricing") or {}, {}).items()
               if k.startswith("one_way")}
    parts = [f"one-way {cov['one_way'] - cov['one_way_empty']}/{cov['one_way']} priced"
             + (f" ({cov['one_way_recovered']} on a retry)" if cov.get("one_way_recovered") else "")]
    if "round_trips" in cov:
        share = cov["round_trips_priced"] / cov["round_trips"] if cov["round_trips"] else 1
        parts.append(f"round trips {cov['round_trips_priced']}/{cov['round_trips']} ({share:.0%})")
    else:
        parts.append("round trips priced not recorded (see the run log)")
    return f"google: {', '.join(parts)}{'  THROTTLED' if df.throttle_note(cov) else ''}"


def emailed(x: dict, d: dict | None = None) -> bool:
    """In the email. From Nov 15 the run marks cards that went out (`emailed`, only when
    the send succeeded); older digests: new, or shown again under "Still available"
    (from Oct 24), unless the digest says nothing was sent (failed or no email)."""
    if d is not None:
        if any("emailed" in c for _, c in cards(d)):
            return bool(x.get("emailed"))
        if d.get("emailed_new") == 0:
            return False
    return bool(x.get("new") or x.get("reminded"))


# Email rules, with the first run each applies to (rules aren't applied to older digests).
MARGIN_FROM = "2026-10-14"           # EMAIL_MARGIN, Oct 13 evening
STILL_AVAILABLE_FROM = "2026-10-24"  # "Still available" section, Oct 23 evening
TAXES_UNKNOWN_FROM = "2026-11-15"    # cards without reported taxes stay off the email
WIDER_MARGINS_FROM = "2026-12-19"    # EMAIL_MARGIN 1.10 -> 1.20, USUAL_FARE_MARGIN 1.00 -> 1.10


def email_margins(run_day: str) -> tuple[float, float]:
    """(margin on today's fare, margin at the usual fare) the run on run_day applied."""
    import deal_finder as df
    if run_day >= WIDER_MARGINS_FROM:
        return df.EMAIL_MARGIN, df.USUAL_FARE_MARGIN
    return 1.10, 1.0


def offline(d: dict, quotes: list[dict] | None = None) -> int:
    import deal_finder as df
    problems = 0
    run_day = d.get("generated_at") or ""
    margin, usual_margin = email_margins(run_day)
    old = 0
    under_typ: list[str] = []
    v, scan = d.get("verification", {}), d.get("scan", {})
    print(f"generated {d.get('generated_at')}  emailed {d.get('emailed_new')}  "
          f"email_failed {d.get('email_failed') or 'none'}")
    n = scan.get("candidates")
    print(f"scan: {f'{n:,}' if isinstance(n, int) else '?'} awards, {scan.get('calls')} calls, "
          f"failed {scan.get('failed') or 'none'}, aborted {scan.get('aborted', False)}, "
          f"quota_exhausted {scan.get('quota_exhausted', False)}")
    print(f"verification: {v.get('trip_lookups')} flight lookups (normal ~50-80), "
          f"hit_budget {v.get('hit_budget')}; round-trip checks {d.get('round_trip_checks')}")
    print(google_line(d))
    for sec, x in cards(d):
        flags = []
        cpp = (x["cash_price"] - x["taxes_usd"]) / x["points"] * 100
        surplus = x["cash_price"] - x["taxes_usd"] - x["points"] * x["baseline_cpp"] / 100
        if abs(cpp - x["cpp"]) > 0.01:
            flags.append(f"CPP should be {cpp:.2f}")
        if abs(surplus - x["surplus_usd"]) > 1:
            flags.append(f"surplus should be {surplus:.0f}")
        if x["cpp"] < bar_of(x):
            flags.append("BELOW BAR")
        if x.get("unverified"):
            flags.append("UNVERIFIED")
        sent = emailed(x, d)
        if x.get("rt_unavailable"):
            flags.append("RT ESTIMATED EMAILED" if sent else "RT ESTIMATED")
        if sent and x.get("taxes_unknown") and run_day >= TAXES_UNKNOWN_FROM:
            flags.append("TAXES UNKNOWN EMAILED")
        # cpp is stored rounded to 2 places; allow that much before calling it under
        if sent and run_day >= MARGIN_FROM and x["cpp"] + 0.005 < bar_of(x) * margin:
            flags.append(f"EMAILED UNDER {margin:.2f}x BAR")
        if (x.get("reminded") and sent and run_day >= STILL_AVAILABLE_FROM
                and x["cpp"] + 0.005 < bar_of(x) * df.STILL_AVAILABLE_MULTIPLE):
            flags.append(f"AGAIN UNDER {df.STILL_AVAILABLE_MULTIPLE:g}x BAR")
        if sent and x.get("slow") and run_day >= "2026-10-19":
            flags.append("SLOW EMAILED")  # long trips aren't emailed from Oct 19 (worth_emailing)
        at_typ = x.get("cpp_at_typical")
        if at_typ is not None and sent and at_typ + 0.005 < bar_of(x) * usual_margin:
            # broke the rule: a problem, not a card the rule held back (worth_emailing, from Oct 20)
            flags.append("EMAILED UNDER BAR AT USUAL FARE" if usual_margin == 1.0
                         else f"EMAILED UNDER {usual_margin:.2f}x BAR AT USUAL FARE")
        elif at_typ is not None and not sent and at_typ < bar_of(x):
            under_typ.append(f"{x['origin']}-{x['dest']} {at_typ:.2f}c")
        fetched = old_fare(x, quotes or [], d["generated_at"]) if d.get("generated_at") else None
        if fetched:
            old += 1
            # Only an emailed card counts as a problem: a site card on an old fare happens
            # when the fresh lookup came back empty (the saved fare is kept on purpose).
            flags.append(f"OLD FARE ({fetched})" if sent else f"old fare ({fetched})")
        problems += any(f for f in flags if not f.startswith("old fare"))
        if sent or flags:
            t = x.get("trip") or {}
            print(f"{sec:5} {'NEW  ' if x.get('new') else 'AGAIN' if x.get('reminded') else '     '}{x['origin']}-{x['dest']} {x['cabin'][:4]} "
                  f"{x['program'][:18]:18} {x['date']} {x['points']:>7,}+${x['taxes_usd']:.0f} "
                  f"${x['cash_price']:.0f} {x['cpp']:.2f}c/bar {bar_of(x):.2f} "
                  f"| {' · '.join(t.get('flights') or ['no flights'])}"
                  f"{' SLOW' if x.get('slow') else ''} {' '.join(flags)}")
    print(f"fares: {old} of {len(cards(d))} published card(s) on an earlier day's fare (expected ~0 from Oct 19)")
    if any("cpp_at_typical" in x for _, x in cards(d)):
        # Kept out of the email by the usual-fare rule (Oct 20). Tally these against
        # emailed cards that still fall below the bar (docs/decisions.md, Oct 19).
        print(f"usual fare: {len(under_typ)} card(s) under the bar at the route's usual fare, "
              f"not emailed{': ' + ', '.join(under_typ) if under_typ else ''}")
    again = [x for _, x in cards(d) if x.get("reminded") and emailed(x, d)]
    if again:
        print(f"still available: {len(again)} earlier deal(s) shown again (AGAIN), not counted as repeats")
        if len(again) > df.STILL_AVAILABLE_MAX and run_day >= STILL_AVAILABLE_FROM:
            print(f"TOO MANY STILL AVAILABLE: {len(again)} (max {df.STILL_AVAILABLE_MAX})")
            problems += 1
    print(f"{problems} card(s) with problems")
    return problems


def live(d: dict) -> None:
    import flight_search as f
    from deal_finder import price_cabin
    cutoff = (date.today() + timedelta(days=1)).isoformat()
    print("\nLive re-price of emailed cards (Google Flights; one-way and half a round trip):")
    for sec, x in cards(d):
        if not emailed(x, d) or x["date"] <= cutoff:
            continue
        cab, dep = price_cabin(x["cabin"]), date.fromisoformat(x["date"])
        nonstop = (x.get("trip") or {}).get("nonstop")

        def cheapest(offers):
            pool = [o for o in offers if o.stops <= 1] if nonstop else offers
            return min((o.price_usd for o in (pool or offers)), default=None)
        try:
            ow = cheapest(f._fetch_offers_fast_flights(x["origin"], x["dest"], x["date"], cab))
        except Exception:
            ow = None
        try:
            ret = (dep + timedelta(days=x.get("rt_stay_nights") or 7)).isoformat()
            rt = cheapest(f.search_round_trip_offers(x["origin"], x["dest"], x["date"], ret, cab))
            half = rt / 2 if rt else None
        except Exception:
            half = None
        fares = [p for p in (ow, half) if p]
        if not fares:
            print(f"  {x['origin']}-{x['dest']} {x['cabin'][:4]} {x['date']}: no live fare (Google throttling?)")
            continue
        now = min(fares)
        cpp = (now - x["taxes_usd"]) / x["points"] * 100
        print(f"  {x['origin']}-{x['dest']} {x['cabin'][:4]} {x['program'][:14]:14} {x['date']} "
              f"email {x['cpp']:.2f}c (${x['cash_price']:.0f}) -> live {cpp:.2f}c (${now:.0f}, "
              f"{(now / x['cash_price'] - 1) * 100:+.0f}%) bar {bar_of(x):.2f}"
              f"{'  BELOW BAR NOW' if cpp < bar_of(x) else ''}")


# Added Nov 7 2026: same 60 days as deal_finder.ROUTE_MEMORY_DAYS, written out so the
# check doesn't move if that constant does. Reading only the last 10 digests hid 18
# re-sends of trips emailed 14-26 days earlier (Oct 26-Nov 7).
REPEAT_WINDOW_DAYS = 60


def repeats(n: int = 10) -> None:
    """Per emailed digest (last n printed), new cards whose trip was emailed in the 60 days
    before. Re-sends that are materially better are allowed by the rule and counted apart."""
    import deal_finder as df
    from datetime import date
    revs = subprocess.run(["git", "log", f"-{n + REPEAT_WINDOW_DAYS}", "--format=%h %ad", "--date=short",
                           "--", "deal_digest.json"], capture_output=True, text=True, cwd=ROOT).stdout.split("\n")
    seen: dict[str, tuple[str, dict]] = {}
    runs: set[str] = set()
    lines: list[str] = []
    for rev, day in [r.split() for r in revs if r][::-1]:
        d = load(rev)
        # One run, once: a hand commit of a digest (Nov 7's history refill d1dc0f9 has
        # b548a07's generated_at) is not a second email. The day is the run's UTC date;
        # the commit date is Eastern after 8 PM.
        gen = d.get("generated_at")
        if gen:
            if gen in runs:
                continue
            runs.add(gen)
            day = gen[:10]
        if not d.get("emailed_new"):
            continue
        new = [x for _, x in cards(d) if x.get("new") and emailed(x, d)]
        rep, better = [], 0
        for x in new:
            k = df.route_report_key(x)
            prev = seen.get(k)
            if prev and (date.fromisoformat(day) - date.fromisoformat(prev[0])).days < REPEAT_WINDOW_DAYS:
                if df.materially_better(x, prev[1]):
                    better += 1
                else:
                    rep.append(k)
        for x in new:
            seen[df.route_report_key(x)] = (day, x)
        lines.append(f"{day} {rev}: {len(new)} emailed, {len(rep)} repeat a trip emailed before"
                     + (f": {', '.join(rep[:6])}" if rep else "")
                     + (f" (+{better} re-sent materially better, allowed)" if better else ""))
    for line in lines[-n:]:
        print(line)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("rev", nargs="?", default="HEAD")
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--repeats", action="store_true")
    a = ap.parse_args()
    if a.repeats:
        repeats()
        return
    d = load(a.rev)
    offline(d, load_quotes(a.rev))
    if a.live:
        live(d)


if __name__ == "__main__":
    main()
