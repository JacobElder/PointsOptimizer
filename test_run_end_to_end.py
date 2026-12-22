"""One test that runs deal_finder.run() start to finish with fake providers.

Every earlier bug in this pipeline (the round-trip valuation being overwritten,
unverified deals reaching the top 20) survived because the pieces were only ever
tested in isolation.
"""

import json
from datetime import date, timedelta

import award_scanner
import award_trips
import cash_quotes
import deal_finder


def _award(dest, cabin, source, points, day_offset, seats=2):
    return award_scanner.AwardCandidate(
        id=f"{source}{dest}{cabin}{points}", source=source,
        program=award_scanner.seats_aero.SOURCE_TO_PARTNER.get(source, source),
        origin="JFK", dest=dest, date=(date.today() + timedelta(days=day_offset)).isoformat(),
        cabin=cabin, points=points, taxes=50.0, taxes_currency="USD", seats=seats, direct=False,
        airlines="AC", distance=4000, updated_at="2099-01-01T00:00:00Z")


def _fake_pipeline(tmp_path, monkeypatch, awards):
    """Wire run() to fake providers: no network, no seats.aero quota spent."""
    monkeypatch.setattr(deal_finder, "DIGEST_PATH", str(tmp_path / "digest.json"))
    monkeypatch.setattr(deal_finder.award_history, "HISTORY_PATH", str(tmp_path / "history.json"))
    monkeypatch.setattr(cash_quotes, "QUOTES_PATH", str(tmp_path / "quotes.json"))
    monkeypatch.setattr(award_scanner, "scan", lambda *a, **k: (awards, {
        "calls": 12, "rows": len(awards), "stale": 0, "sources": ["aeroplan", "flyingblue"],
        "rate_limit_remaining": "900", "candidates": len(awards), "truncated": [],
        "quota_exhausted": False, "per_source": {"aeroplan": 3, "flyingblue": 1}}))
    monkeypatch.setattr(award_scanner, "remaining_calls", lambda *a, **k: 900)
    monkeypatch.setattr(deal_finder.ledger, "load_program_balances", lambda: {})
    monkeypatch.setattr(deal_finder.ledger, "load_balances", lambda: {"chase_ur": 200000})
    monkeypatch.setattr(deal_finder, "load_watchlist", lambda config: [])
    # The fake $1,800 fares sit just above the fare model's usual fare for these routes
    # (FRA: $1,387 -> 1.02x the bar), so the Dec 18 USUAL_FARE_MARGIN would hold back the
    # cards these tests email. The rule has its own test (test_thin_margins_are_not_emailed).
    monkeypatch.setattr(deal_finder, "USUAL_FARE_MARGIN", 1.0)

    def _fetch_offers(origin, dest, day, cabin, max_results=100):
        seg = deal_finder.flight_search.FlightSegment(
            airline="Air Canada", flight_number="AC1", dep_airport=origin, dep_airport_name=origin,
            dep_time=f"{day} 10:00", arr_airport=dest, arr_airport_name=dest, arr_time=f"{day} 20:00",
            duration_minutes=600, airline_code="AC")
        return [deal_finder.flight_search.FlightOffer(price_usd=3600.0, cabin=cabin,
                                                     total_duration_minutes=600, segments=[seg],
                                                     layovers=[], provider="test")]

    monkeypatch.setattr(deal_finder.flight_search, "search_cash_price", _fetch_offers)
    monkeypatch.setattr(deal_finder.flight_search, "search_round_trip_offers",
                        lambda o, d, dep, ret, cabin: _fetch_offers(o, d, dep, cabin))
    monkeypatch.setattr(award_trips, "fetch", lambda aid, cabin, points, **k: award_trips.TripInfo(
        flights=["AC1 JFK–ZRH"], connections=[], duration_min=600, departs_at="", arrives_at="",
        leg_cabins=[cabin.lower()], mixed_cabin=False, lower_cabin_legs=[], carriers="Air Canada",
        booking_url="https://example.com", booking_label="Book", other_itineraries=0,
        airport_changes=[], stops=0, nonstop=True, seats=2, current_points=points,
        price_matches=True))


def test_resend_reports_again_without_wiping_the_email_history(tmp_path, monkeypatch):
    """--resend must ignore the 14-day cooldown for THIS email without clearing the
    history: wiping it would re-email every deal again on the next normal run."""
    award = _award("ZRH", "BUSINESS", "aeroplan", 50000, 60)  # 1.33x the bar: clears the 1.20x email margin
    _fake_pipeline(tmp_path, monkeypatch, [award])
    monkeypatch.setattr(deal_finder, "_load_digest", lambda: {
        "reported": {"old|JFK|LIS|ECONOMY|20000|2027-02-02": "2099-01-01T00:00:00"}})

    # The email path must actually run: with send_email=False the block that touches
    # `reported` is never reached, so the test could not see the wipe it is named for.
    sent = []
    monkeypatch.setattr(deal_finder.deal_email, "is_configured", lambda: True)
    monkeypatch.setattr(deal_finder.deal_email, "send_digest_email",
                        lambda sections, subject, intro, **kw: sent.append(subject))

    out = deal_finder.run(max_lookups=10, top=5, send_email=True, resend=True, log=lambda m: None)
    assert sent, "no email was sent, so the history code never ran"

    zrh = next(d for d in out["top"] if d["dest"] == "ZRH")
    assert zrh["new"] is True  # resend ignores the cooldown
    assert "old|JFK|LIS|ECONOMY|20000|2027-02-02" in out["reported"]  # history survives


def test_full_run_produces_a_sane_digest(tmp_path, monkeypatch):
    awards = [
        _award("ZRH", "BUSINESS", "aeroplan", 60000, 60),      # strong deal
        _award("JFK", "BUSINESS", "aeroplan", 65000, 70),      # its return leg (dest JFK)
        _award("LIS", "ECONOMY", "flyingblue", 20000, 90),     # economy deal
        _award("CDG", "BUSINESS", "aeroplan", 300000, 80),     # priced but far below bar
    ]
    awards[1].origin, awards[1].dest = "ZRH", "JFK"

    monkeypatch.setattr(deal_finder, "DIGEST_PATH", str(tmp_path / "digest.json"))
    monkeypatch.setattr(deal_finder.award_history, "HISTORY_PATH", str(tmp_path / "history.json"))
    monkeypatch.setattr(cash_quotes, "QUOTES_PATH", str(tmp_path / "quotes.json"))
    monkeypatch.setattr(award_scanner, "scan", lambda *a, **k: (awards, {
        "calls": 12, "rows": len(awards), "stale": 0, "sources": ["aeroplan", "flyingblue"],
        "rate_limit_remaining": "900", "candidates": len(awards), "truncated": [],
        "quota_exhausted": False, "per_source": {"aeroplan": 3, "flyingblue": 1}}))
    monkeypatch.setattr(award_scanner, "remaining_calls", lambda *a, **k: 900)
    monkeypatch.setattr(deal_finder.ledger, "load_program_balances", lambda: {})
    monkeypatch.setattr(deal_finder.ledger, "load_balances", lambda: {"chase_ur": 200000})

    fares = {"ZRH": 3600.0, "LIS": 1400.0, "CDG": 2500.0, "JFK": 3400.0}

    def _fetch_offers(origin, dest, day, cabin, max_results=100):
        price = fares.get(dest, 1000.0)
        seg = deal_finder.flight_search.FlightSegment(
            airline="Air Canada", flight_number="AC1", dep_airport=origin, dep_airport_name=origin,
            dep_time=f"{day} 10:00", arr_airport=dest, arr_airport_name=dest, arr_time=f"{day} 20:00",
            duration_minutes=600, airline_code="AC")
        return [deal_finder.flight_search.FlightOffer(price_usd=price, cabin=cabin,
                                                      total_duration_minutes=600, segments=[seg],
                                                      layovers=[], provider="test")]

    monkeypatch.setattr(deal_finder.flight_search, "search_cash_price", _fetch_offers)
    monkeypatch.setattr(deal_finder.flight_search, "search_round_trip_offers",
                        lambda o, d, dep, ret, cabin: _fetch_offers(o, d, dep, cabin) * 1)
    monkeypatch.setattr(award_trips, "fetch", lambda aid, cabin, points, **k: award_trips.TripInfo(
        flights=["AC1 JFK–ZRH"], connections=[], duration_min=600, departs_at="2027-01-01T10:00:00Z",
        arrives_at="2027-01-01T20:00:00Z", leg_cabins=[cabin.lower()], mixed_cabin=False,
        lower_cabin_legs=[], carriers="Air Canada", booking_url="https://example.com",
        booking_label="Book", other_itineraries=0, airport_changes=[], stops=0, nonstop=True,
        seats=2, current_points=points, price_matches=True))

    # A watchlist entry covering the same destination, so the watchlist section is
    # exercised too, not just the general top list.
    monkeypatch.setattr(deal_finder, "load_watchlist",
                        lambda config: [deal_finder.WatchEntry(label="Switzerland", dests=["ZRH"])])

    out = deal_finder.run(max_lookups=10, top=5, send_email=False, log=lambda m: None)

    assert out["top"], "a strong deal should be reported"
    # One award, one card: ZRH is claimed by the watchlist, so the general top list
    # doesn't repeat it on another date at another value.
    watch_deals = [d for g in out["watchlist"] for d in g["deals"]]
    assert [d["dest"] for d in watch_deals] == ["ZRH"]
    assert all(d["dest"] != "ZRH" for d in out["top"])

    zrh = watch_deals[0]
    # Round-trip half (1800) beats the one-way (3600) and survives verification.
    assert zrh["cash_price"] == 1800.0 and "round trip" in zrh["cash_basis"]
    assert zrh["cpp"] == pytest.approx((1800.0 - 50.0) / 60000 * 100, abs=0.01)  # digest rounds to 3dp
    assert zrh["trip"] is not None and zrh["trip"]["booking_url"]
    assert zrh["unverified"] is False and zrh["watch_bar"]
    # The return leg from the same scan is paired in, and watchlist cards are
    # serialized late enough to carry it.
    assert zrh["return_option"]["points"] == 65000
    # Balances never reach the public digest.
    assert not any(k in zrh for k in ("pay_summary", "held_miles", "bookable_now"))
    # A 300k-point award is far below its bar and must not be reported.
    assert all(d["dest"] != "CDG" for d in out["top"] + watch_deals)

    # The digest is valid JSON on disk with the history recorded alongside.
    with open(deal_finder.DIGEST_PATH) as f:
        assert json.load(f)["top"]
    with open(deal_finder.award_history.HISTORY_PATH) as f:
        assert json.load(f)


import pytest  # noqa: E402  (kept last so the module reads top-down)


def test_digest_records_what_verification_cost(tmp_path, monkeypatch):
    """Without this the digest can't answer "were these checked, and what did it
    take?" -- the question the unverified flag exists to raise."""
    _fake_pipeline(tmp_path, monkeypatch, [_award("ZRH", "BUSINESS", "aeroplan", 60000, 60)])
    out = deal_finder.run(max_lookups=10, top=5, send_email=False, log=lambda m: None)
    v = out["verification"]
    assert v["trip_lookups"] >= 1 and v["hit_budget"] is False
    assert v["gone_or_repriced"] == 0 and v["lookup_failed"] == 0


def test_deal_barely_over_its_bar_is_listed_but_not_emailed(tmp_path, monkeypatch):
    """Oct 6-13: every emailed card that fell below its bar at the next day's fares had
    cleared it by under 10% (JFK-GCM by 3%, JFK-NRT 9%, EWR-HKG 7%); none with 10%+
    fell. A card that thin stays on the site but is not emailed, and is not recorded
    as sent, so it can still go out later if the margin grows."""
    thin = _award("ZRH", "BUSINESS", "aeroplan", 64000, 60)   # ~4% over the bar
    wide = _award("FRA", "BUSINESS", "aeroplan", 50000, 61)   # ~34% over
    _fake_pipeline(tmp_path, monkeypatch, [thin, wide])
    monkeypatch.setattr(deal_finder, "_load_digest", lambda: {})
    sent = []
    monkeypatch.setattr(deal_finder.deal_email, "is_configured", lambda: True)
    monkeypatch.setattr(deal_finder.deal_email, "send_digest_email",
                        lambda sections, subject, intro, **kw: sent.append(
                            [d["dest"] for _, _, ds in sections for d in ds]))

    out = deal_finder.run(max_lookups=10, top=5, send_email=True, log=lambda m: None)

    zrh = next(d for d in out["top"] if d["dest"] == "ZRH")
    fra = next(d for d in out["top"] if d["dest"] == "FRA")
    assert 1.0 <= zrh["cpp"] / zrh["great_floor"] < 1.05  # the setup is what it says
    assert fra["cpp"] / fra["great_floor"] > 1.2
    assert sent == [["FRA"]]
    assert zrh["new"] is False and fra["new"] is True
    assert "aeroplan|JFK|ZRH|BUSINESS" not in out["reported_routes"]


def test_throttled_run_records_google_coverage_and_says_so_in_the_email(tmp_path, monkeypatch):
    """Oct 14: Google left 130 of 234 one-way lookups and 315 of 571 round trips empty.
    The only trace was a ::warning in the Actions log; the digest kept just "571 checks"
    and the email read like a normal day with fewer deals."""
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")
    # ZRH's round trips all come back empty; FRA's price, so FRA is emailed (a card on an
    # estimated round trip isn't, from Nov 15) and the email carries the warning.
    _fake_pipeline(tmp_path, monkeypatch, [_award("ZRH", "BUSINESS", "aeroplan", 40000, 60),
                                           _award("FRA", "BUSINESS", "aeroplan", 40000, 61)])
    monkeypatch.setattr(deal_finder, "_load_digest", lambda: {})
    priced = deal_finder.flight_search.search_round_trip_offers
    monkeypatch.setattr(deal_finder.flight_search, "search_round_trip_offers",
                        lambda o, d, *a, **k: [] if d == "ZRH" else priced(o, d, *a, **k))
    warnings = []
    monkeypatch.setattr(deal_finder.deal_email, "is_configured", lambda: True)
    monkeypatch.setattr(deal_finder.deal_email, "send_digest_email",
                        lambda sections, subject, intro, warning=None: warnings.append(warning))

    out = deal_finder.run(max_lookups=10, top=5, send_email=True, log=lambda m: None)

    assert out["throttled"] is True and out["runner"] == "github-hosted"  # tools/already_ran.py reads both
    cov = out["google_coverage"]
    assert cov["round_trips"] >= 2 and cov["round_trips_priced"] / cov["round_trips"] < 0.7
    zrh = next(d for d in out["top"] if d["dest"] == "ZRH")
    assert zrh["rt_unavailable"] and not zrh["new"]  # listed, not emailed
    assert cov["one_way"] >= 1 and cov["one_way_empty"] == 0
    assert warnings and "Google Flights limited" in warnings[0]


def _reminder_run(tmp_path, monkeypatch, emailed_days_ago, shown_days_ago=None):
    """ZRH (~1.7x its bar) was emailed before; FRA (~1.3x) is new, so an email goes out."""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    ago = lambda days: (now - timedelta(days=days)).isoformat()
    great = _award("ZRH", "BUSINESS", "aeroplan", 40000, 60)
    fresh = _award("FRA", "BUSINESS", "aeroplan", 50000, 61)
    _fake_pipeline(tmp_path, monkeypatch, [great, fresh])
    digest = {"reported_routes": {"aeroplan|JFK|ZRH|BUSINESS": {
        "at": ago(emailed_days_ago), "cpp": 9.0, "points": 40000}}}
    if shown_days_ago is not None:
        digest["still_available_shown"] = {"aeroplan|JFK|ZRH|BUSINESS": ago(shown_days_ago)}
    monkeypatch.setattr(deal_finder, "_load_digest", lambda: digest)
    sent = []
    monkeypatch.setattr(deal_finder.deal_email, "is_configured", lambda: True)
    monkeypatch.setattr(deal_finder.deal_email, "send_digest_email",
                        lambda sections, subject, intro, **kw: sent.append(
                            {title: [d["dest"] for d in ds] for title, _, ds in sections}))
    out = deal_finder.run(max_lookups=10, top=5, send_email=True, log=lambda m: None)
    assert len(sent) == 1
    reminders = next((v for k, v in sent[0].items() if k.startswith("🔁")), [])
    return out, sent[0], reminders


def test_exceptional_deal_emailed_a_week_ago_comes_back_as_still_available(tmp_path, monkeypatch):
    """Oct 23: 16 of 29 site cards were held back as repeats, 6 of them at 1.5x+ their bar
    (JFK-LHR Virgin premium economy 10,500 pts at 2.15x). One email is easy to miss, and
    the inbox can't say a deal is still bookable. Show it again once, in its own section,
    never as a new deal."""
    out, sections, reminders = _reminder_run(tmp_path, monkeypatch, emailed_days_ago=8)
    zrh = next(d for d in out["top"] if d["dest"] == "ZRH")
    assert zrh["cpp"] / zrh["great_floor"] >= 1.5  # the setup is what it says
    assert zrh["new"] is False
    assert reminders == ["ZRH"]
    assert all("ZRH" not in v for k, v in sections.items() if not k.startswith("🔁"))
    assert zrh["reminded"] is True
    assert "aeroplan|JFK|ZRH|BUSINESS" in out["still_available_shown"]
    # Its 14-day repeat clock isn't reset: it was not emailed as new.
    assert out["reported_routes"]["aeroplan|JFK|ZRH|BUSINESS"]["cpp"] == 9.0


def test_still_available_waits_a_week_after_the_email(tmp_path, monkeypatch):
    _, _, reminders = _reminder_run(tmp_path, monkeypatch, emailed_days_ago=3)
    assert reminders == []


def test_still_available_shows_a_deal_at_most_once_a_week(tmp_path, monkeypatch):
    _, _, reminders = _reminder_run(tmp_path, monkeypatch, emailed_days_ago=12, shown_days_ago=2)
    assert reminders == []


def test_deal_emailed_three_weeks_ago_is_not_emailed_as_new_again(tmp_path, monkeypatch):
    """Oct 26-Nov 7: 18 of 37 emailed cards were trips emailed 14-26 days earlier, none
    materially better (JFK-EZE Alaska premium economy 32,500 pts at 4.09c on Oct 19,
    "Still available" Oct 27, "new" Nov 2). The route memory lasted 14 days, and with
    departures 30+ days out the same awards are listed for weeks. An unimproved trip
    comes back only in the Still available section."""
    out, sections, reminders = _reminder_run(tmp_path, monkeypatch, emailed_days_ago=20)
    zrh = next(d for d in out["top"] if d["dest"] == "ZRH")
    assert zrh["cpp"] < 9.0 * 1.15  # not materially better than the earlier email
    assert zrh["new"] is False
    assert all("ZRH" not in v for k, v in sections.items() if not k.startswith("🔁"))
    assert reminders == ["ZRH"]
    # The earlier email is still remembered in the digest the next run reads.
    assert out["reported_routes"]["aeroplan|JFK|ZRH|BUSINESS"]["cpp"] == 9.0


def test_route_memory_runs_out_after_sixty_days(tmp_path, monkeypatch):
    out, sections, _ = _reminder_run(tmp_path, monkeypatch, emailed_days_ago=61)
    zrh = next(d for d in out["top"] if d["dest"] == "ZRH")
    assert zrh["new"] is True
    assert any("ZRH" in v for k, v in sections.items() if not k.startswith("🔁"))


def test_cards_in_the_sent_email_are_marked_emailed(tmp_path, monkeypatch):
    """`new` says a card qualified, not that it went out (watchlist cards past
    WATCH_EMAIL_MAX, a failed send) and misses Still available cards, so the audit
    couldn't tell which cards the user actually received."""
    out, _, reminders = _reminder_run(tmp_path, monkeypatch, emailed_days_ago=8)
    by_dest = {d["dest"]: d for d in out["top"]}
    assert reminders == ["ZRH"]
    assert by_dest["FRA"]["new"] is True and by_dest["FRA"]["emailed"] is True
    assert by_dest["ZRH"]["new"] is False and by_dest["ZRH"]["emailed"] is True  # Still available


def test_nothing_is_marked_emailed_when_the_send_fails(tmp_path, monkeypatch):
    _fake_pipeline(tmp_path, monkeypatch, [_award("FRA", "BUSINESS", "aeroplan", 50000, 61)])
    monkeypatch.setattr(deal_finder, "_load_digest", lambda: {})
    monkeypatch.setattr(deal_finder.deal_email, "is_configured", lambda: True)

    def _fail(*a, **k):
        raise OSError("smtp down")

    monkeypatch.setattr(deal_finder.deal_email, "send_digest_email", _fail)
    out = deal_finder.run(max_lookups=10, top=5, send_email=True, log=lambda m: None)
    fra = next(d for d in out["top"] if d["dest"] == "FRA")
    assert out["email_failed"] and fra["new"] is True and fra["emailed"] is False


def test_every_flight_lookup_is_logged_by_the_phase_that_made_it(tmp_path, monkeypatch):
    """Nov 8-14 logged 99-129 flight lookups a day, but the per-selection lines didn't
    add up to that total: the held-miles selection and the alternatives check made
    lookups without saying so."""
    import re
    zrh = _award("ZRH", "BUSINESS", "aeroplan", 60000, 60)
    lis = _award("LIS", "ECONOMY", "flyingblue", 20000, 90)
    _fake_pipeline(tmp_path, monkeypatch, [zrh, lis])
    monkeypatch.setattr(deal_finder.ledger, "load_program_balances", lambda: {zrh.program: 100000})
    msgs = []
    out = deal_finder.run(max_lookups=10, top=1, send_email=False, log=msgs.append)
    total = out["verification"]["trip_lookups"]
    assert total == 2  # LIS for the top list, ZRH for the held-miles section
    phases = sum(int(m) for line in msgs
                 for m in re.findall(r"(\d+) seats\.aero lookup\(s\)", line))
    assert phases == total, [line for line in msgs if "lookup" in line]
    assert any(f"flight details: {total} checked" in line for line in msgs)
