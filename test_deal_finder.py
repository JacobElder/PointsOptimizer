import math
from datetime import datetime, timedelta, timezone

import pytest

import award_scanner
import award_taxes
import award_trips
import cash_quotes
import deal_finder
import fare_model


def _item(**over):
    item = {
        "ID": "abc", "Source": "aeroplan", "Date": "2027-01-10", "UpdatedAt": "2099-01-01T00:00:00Z",
        "TaxesCurrency": "CAD",
        "JAvailable": True, "JMileageCostRaw": 60000, "JTotalTaxesRaw": 8091,
        "JRemainingSeatsRaw": 2, "JDirectRaw": True, "JAirlinesRaw": "LX",
        "YAvailable": False,
        "Route": {"OriginAirport": "JFK", "DestinationAirport": "ZRH", "Distance": 3920},
    }
    item.update(over)
    return item


def test_parse_converts_taxes_from_cents_and_skips_unavailable_cabins():
    c = award_scanner._parse(_item(), "BUSINESS")
    assert (c.points, c.taxes, c.taxes_currency, c.seats, c.direct) == (60000, 80.91, "CAD", 2, True)
    assert c.program == "Air Canada Aeroplan"
    assert award_scanner._parse(_item(), "ECONOMY") is None


def test_transferable_sources_only_cover_active_pools():
    sources = award_scanner.transferable_sources()
    assert "aeroplan" in sources and "united" in sources      # Chase UR (held)
    assert "qatar" in sources and "alaska" in sources            # Bilt (points kept, no card needed)
    assert "finnair" not in sources and "qantas" not in sources  # only via planned cards (Venture X)
    assert "finnair" in award_scanner.transferable_sources(include_planned=True)


def _rows():
    rows = []
    for dest, miles_mult in (("LHR", 1.0), ("CDG", 1.05), ("MAD", 1.1), ("FCO", 1.2), ("ATH", 1.4),
                             ("PTY", 0.7), ("BOG", 0.8), ("LIM", 1.1), ("SCL", 1.5), ("CAI", 1.6)):
        for cabin, mult in (("ECONOMY", 1.0), ("BUSINESS", 3.5)):
            for i in range(3):
                rows.append({"origin": "JFK", "dest": dest, "cabin": cabin,
                             "price": 400 * miles_mult * mult * (1 + 0.05 * i), "at": ""})
    return rows


def test_fare_model_orders_cabins_and_uses_route_data():
    m = fare_model.FareModel(_rows())
    econ, biz = m.estimate("JFK", "LHR", "ECONOMY"), m.estimate("JFK", "LHR", "BUSINESS")
    assert biz.median_price > 2.5 * econ.median_price
    assert econ.basis == "route" and econ.route_obs == 3
    unseen = m.estimate("JFK", "NRT", "BUSINESS")
    assert unseen.basis == "model" and unseen.sigma_log > econ.sigma_log
    first = m.estimate("JFK", "LHR", "FIRST")
    assert first.median_price > biz.median_price and first.sigma_log > biz.sigma_log


def test_estimate_probability_is_lognormal():
    e = fare_model.Estimate(median_price=1000.0, sigma_log=0.3, route_obs=0, basis="model")
    assert e.prob_at_least(1000.0) == pytest.approx(0.5)
    assert e.prob_at_least(1000.0 * math.exp(0.3)) == pytest.approx(0.1587, abs=1e-3)
    assert e.prob_at_least(0) == 1.0


def _scored(dest, cabin, source, origin, points, cash, date="2027-01-10"):
    c = award_scanner.AwardCandidate(
        id="x", source=source, program=source.title(), origin=origin, dest=dest, date=date, cabin=cabin,
        points=points, taxes=50.0, taxes_currency="USD", seats=2, direct=True, airlines="", distance=3000,
        updated_at="")
    est = fare_model.Estimate(cash, 0.3, 0, "model")
    s = deal_finder.Scored(c, 50.0, est, 2.0 if cabin == "BUSINESS" else 1.5, 0.0, 0.5)
    deal_finder._apply_quote(s, cash_quotes.Quote(origin, dest, cabin, date, cash, None, "test", ""))
    return s


def test_shortlist_collapses_same_trip_and_reserves_economy_slots():
    scored = [
        _scored("CAI", "BUSINESS", "aeroplan", "EWR", 75000, 3400),
        _scored("CAI", "BUSINESS", "aeroplan", "EWR", 75000, 3300, date="2027-01-12"),
        _scored("CAI", "BUSINESS", "united", "EWR", 88000, 3400),
        _scored("CAI", "BUSINESS", "aeroplan", "JFK", 75000, 2900),
        _scored("ZRH", "BUSINESS", "aeroplan", "JFK", 60000, 2800),
        _scored("FRA", "BUSINESS", "aeroplan", "JFK", 60000, 2300),
        _scored("LIR", "ECONOMY", "jetblue", "JFK", 12000, 700),
        _scored("PTY", "ECONOMY", "united", "EWR", 20000, 200),  # below the bar -> excluded
    ]
    top = deal_finder.shortlist(scored, top=3, min_economy=1)
    assert [(s.c.dest, s.c.cabin) for s in top] == [("CAI", "BUSINESS"), ("ZRH", "BUSINESS"), ("LIR", "ECONOMY")]
    cai = top[0]
    assert cai.other_dates == ["2027-01-12"]
    assert len(cai.alternatives) == 2 and any("United" in a for a in cai.alternatives)


def test_first_class_is_priced_against_business_fare(monkeypatch):
    seen = []

    def _quote(origin, dest, date, cabin, **k):
        seen.append(cabin)
        return cash_quotes.Quote(origin, dest, cabin, date, 5000.0, None, "test", "2026-01-01T00:00:00Z")

    monkeypatch.setattr(cash_quotes, "get_quote", _quote)
    monkeypatch.setattr(cash_quotes, "load", lambda: [])
    s = _scored("DEL", "FIRST", "united", "EWR", 220000, 1.0)
    s.cash = s.cpp = s.surplus = None
    s.p_great = 0.9
    deal_finder.price_promising([s], max_lookups=5, log=lambda m: None)
    assert seen == ["BUSINESS"] and s.cash == 5000.0


def test_watch_entry_matching_and_bar():
    w = deal_finder.WatchEntry.from_config({"label": "Japan", "dests": ["nrt", "HND"], "cabins": ["business"],
                                            "start": "2027-03-20", "end": "2027-04-10", "bar": 1.8})
    c = _scored("NRT", "BUSINESS", "aeroplan", "JFK", 75000, 3000, date="2027-03-25").c
    assert w.matches(c) and w.bar_for("BUSINESS", "Air Canada Aeroplan") == 1.8
    assert not w.matches(_scored("NRT", "BUSINESS", "aeroplan", "JFK", 75000, 3000, date="2027-05-01").c)
    assert not w.matches(_scored("NRT", "ECONOMY", "aeroplan", "JFK", 35000, 900, date="2027-03-25").c)
    # No bar set: falls back to the program's own bar (Aeroplan 1.5c x 1.6).
    assert deal_finder.WatchEntry.from_config({"dests": ["LIS"]}).bar_for(
        "ECONOMY", "Air Canada Aeroplan") == pytest.approx(2.4)


def test_watch_report_uses_entry_bar_even_below_the_usual_bar():
    w = deal_finder.WatchEntry.from_config({"label": "Lisbon", "dests": ["LIS"], "bar": 1.2})
    s = _scored("LIS", "ECONOMY", "flyingblue", "JFK", 30000, 450)  # 1.33c: below 1.5, above 1.2
    s.watch = [w]
    assert deal_finder.group_leaders([s]) == []
    (group,) = deal_finder.watch_report([s], [w], rt_cache={}, round_trip=False)
    assert len(group["deals"]) == 1 and group["deals"][0][1]["watch_bar"] == 1.2


class _RT:
    def __init__(self, price, stops):
        self.price_usd, self.stops = price, stops


def _trip(**over):
    import award_trips
    base = dict(flights=["X1 A–B"], connections=[], duration_min=600, departs_at="2027-02-09T10:00:00Z",
                arrives_at="2027-02-09T18:00:00Z", leg_cabins=["business"], mixed_cabin=False,
                lower_cabin_legs=[], carriers="", booking_url=None, booking_label=None,
                other_itineraries=0, airport_changes=[], stops=0, nonstop=True, seats=2,
                current_points=88000, price_matches=True)
    base.update(over)
    return award_trips.TripInfo(**base)


def test_round_trip_half_replaces_higher_one_way_fare(monkeypatch):
    s = _scored("CPT", "BUSINESS", "united", "EWR", 88000, 5084, date="2027-02-09")
    s.one_way_cash = 5084.0
    monkeypatch.setattr(deal_finder.flight_search, "search_round_trip_offers",
                        lambda *a, **k: [_RT(5038.0, 1), _RT(3000.0, 3)])
    s.trip = _trip(nonstop=True)  # a confirmed nonstop compares against <=1-stop fares
    from datetime import date
    assert deal_finder.apply_round_trip(s, {}, today=date(2026, 9, 16))
    assert s.cash == 2519.0 and s.round_trip_half == 2519.0  # 3-stop RT ignored for a nonstop award
    assert "round trip" in s.cash_basis and s.cpp == pytest.approx((2519 - 50) / 88000 * 100)


def test_round_trip_does_not_raise_a_cheaper_one_way(monkeypatch):
    s = _scored("LIS", "ECONOMY", "flyingblue", "JFK", 20000, 292, date="2026-11-12")
    s.one_way_cash = 292.0
    monkeypatch.setattr(deal_finder.flight_search, "search_round_trip_offers", lambda *a, **k: [_RT(700.0, 1)])
    from datetime import date
    deal_finder.apply_round_trip(s, {}, today=date(2026, 9, 16))
    assert s.cash == 292.0 and s.round_trip_half == 350.0


def test_watch_budget_is_shared_round_robin(monkeypatch):
    big = deal_finder.WatchEntry.from_config({"label": "Caribbean", "dests": ["SJU"]})
    small = deal_finder.WatchEntry.from_config({"label": "Peru", "dests": ["LIM"]})
    cands = []
    for i in range(20):
        s = _scored("SJU", "ECONOMY", "jetblue", "JFK", 10000, 1.0, date=f"2027-01-{i + 1:02d}")
        s.cash = s.cpp = s.surplus = None
        s.watch, s.p_watch, s.p_great = [big], 0.9, 0.9
        cands.append(s)
    peru = _scored("LIM", "ECONOMY", "united", "JFK", 20000, 1.0)
    peru.cash = peru.cpp = peru.surplus = None
    peru.watch, peru.p_watch, peru.p_great = [small], 0.3, 0.3
    cands.append(peru)
    looked_up = []

    def _quote(origin, dest, date, cabin, **k):
        looked_up.append(dest)
        return cash_quotes.Quote(origin, dest, cabin, date, 500.0, None, "test", "2026-09-16T00:00:00Z")

    monkeypatch.setattr(cash_quotes, "get_quote", _quote)
    monkeypatch.setattr(cash_quotes, "load", lambda: [])
    stats = deal_finder.price_promising(cands, max_lookups=0, log=lambda m: None,
                                        max_watch_lookups=2, watchlist=[big, small])
    assert sorted(looked_up) == ["LIM", "SJU"] and stats["watch_live"] == 2 and stats["live"] == 0


def test_held_miles_report_only_includes_fully_covered_awards():
    cheap = _scored("LIR", "ECONOMY", "jetblue", "JFK", 15000, 700)
    pricey = _scored("PTY", "ECONOMY", "jetblue", "JFK", 30000, 900)
    for s in (cheap, pricey):
        s.held_miles = 22516
    (only,) = deal_finder.held_miles_report([cheap, pricey], rt_cache={}, round_trip=False)
    assert only is cheap and only.bookable_now
    d = pricey.to_dict()
    assert d["bookable_now"] is False and d["top_up_needed"] == 30000 - 22516


def test_held_program_sources_are_added_to_scan():
    assert award_scanner.sources_for_programs(["American Airlines AAdvantage", "Delta SkyMiles",
                                               "Southwest Rapid Rewards"]) == ["american", "delta"]


def test_awards_with_unreported_seat_count_still_rank():
    s = _scored("ANU", "ECONOMY", "american", "JFK", 9500, 388)
    s.c.seats = 0  # American always reports 0 ("unknown")
    assert deal_finder.group_leaders([s]) == [s]


def test_mixed_cabin_and_airport_change_rank_lower():
    import award_trips
    base = dict(flights=["X1 A–B"], connections=[], duration_min=600, departs_at="", arrives_at="",
                leg_cabins=["business"], carriers="", booking_url=None, booking_label=None, other_itineraries=0)
    clean = _scored("ZRH", "BUSINESS", "united", "EWR", 88000, 3000)
    mixed = _scored("ZRH", "BUSINESS", "united", "EWR", 88000, 3000)
    change = _scored("ZRH", "BUSINESS", "united", "EWR", 88000, 3000)
    clean.trip = award_trips.TripInfo(**base, mixed_cabin=False, lower_cabin_legs=[], airport_changes=[])
    mixed.trip = award_trips.TripInfo(**base, mixed_cabin=True, lower_cabin_legs=["X1 (economy)"], airport_changes=[])
    change.trip = award_trips.TripInfo(**base, mixed_cabin=False, lower_cabin_legs=[], airport_changes=["DCA → IAD"])
    assert clean.rank_value > change.rank_value > mixed.rank_value


def test_round_trip_falls_back_to_a_shorter_stay_near_the_booking_window(monkeypatch):
    from datetime import date, timedelta
    today = date(2026, 9, 22)
    depart = today + timedelta(days=327)  # a 7-night return is past the 330-day window
    asked = []

    def _rt(o, d, dep, ret, cabin):
        asked.append(ret)
        return [_RT(4000.0, 1)]

    monkeypatch.setattr(deal_finder.flight_search, "search_round_trip_offers", _rt)
    s = _scored("ATH", "BUSINESS", "united", "EWR", 88000, 3500, date=depart.isoformat())
    s.one_way_cash = 3500.0
    assert deal_finder.apply_round_trip(s, {}, today=today) is True
    assert asked == [(depart + timedelta(days=2)).isoformat()]
    assert s.cash == 2000.0 and s.rt_unavailable is False


def test_no_round_trip_possible_marks_and_demotes(monkeypatch):
    from datetime import date, timedelta
    today = date(2026, 9, 22)
    s = _scored("ATH", "BUSINESS", "united", "EWR", 88000, 3500,
                date=(today + timedelta(days=330)).isoformat())
    s.one_way_cash = 3500.0
    before = s.rank_value
    assert deal_finder.apply_round_trip(s, {}, today=today) is False
    assert s.rt_unavailable is True and s.rank_value < before


def test_still_bookable_drops_gone_repriced_and_soldout_awards():
    gone = _scored("ATH", "BUSINESS", "united", "EWR", 88000, 3500)
    repriced = _scored("ACC", "ECONOMY", "flyingblue", "JFK", 33000, 900)
    soldout = _scored("JNB", "BUSINESS", "united", "EWR", 88000, 3500)
    unknown_seats = _scored("GCM", "ECONOMY", "american", "JFK", 10000, 320)
    ok = _scored("DUB", "BUSINESS", "alaska", "JFK", 55000, 2600)
    gone.trip = None
    repriced.trip = _trip(price_matches=False, current_points=91000)
    soldout.trip = _trip(seats=0)
    unknown_seats.trip = _trip(seats=0)  # American always reports 0 = unknown
    ok.trip = _trip(seats=3)
    reporting = {"united", "flyingblue", "alaska"}
    assert [deal_finder.still_bookable(s, reporting) for s in (gone, repriced, soldout, unknown_seats, ok)] \
        == [False, False, False, True, True]


def test_a_zero_seat_count_the_trip_lookup_never_reports_is_not_sold_out():
    """Nov 6-16: the scan started reporting American seat counts, so American joined
    the programs whose 0 is trusted, but its trip details report 0 on every
    itinerary. All 42 American checks in the logs came back "gone" and no American
    card has been published since Nov 6 (1-5 a day before)."""
    s = _scored("ANU", "ECONOMY", "american", "JFK", 9500, 320)
    s.trip = _trip(seats=0)
    s.trip.seats_known = False
    assert deal_finder.still_bookable(s, {"american", "united"}) is True
    s.trip.seats_known = True  # the lookup does report counts: a 0 is sold out
    assert deal_finder.still_bookable(s, {"american", "united"}) is False


def test_a_demoted_leader_does_not_take_its_destination_group_down(monkeypatch):
    # Leader looks best on the one-way fare but is gone; the runner-up should be reported.
    leader = _scored("ZRH", "BUSINESS", "aeroplan", "JFK", 60000, 3000)
    runner_up = _scored("ZRH", "BUSINESS", "aeroplan", "EWR", 50000, 2000)
    leader.c.id, runner_up.c.id = "leader", "runner"
    monkeypatch.setattr(deal_finder.award_trips, "fetch",
                        lambda aid, *a, **k: None if aid == "leader" else _trip())
    out = deal_finder.verify_leaders([leader, runner_up], [leader, runner_up], None, {},
                                     {"aeroplan"}, round_trip=False)
    assert [s.c.origin for s in out] == ["EWR"]


def test_a_failed_lookup_keeps_the_deal_but_flags_it(monkeypatch):
    """seats.aero timing out is not proof the award is gone: dropping it silently
    empties the digest whenever the tail of a run gets rate-limited."""
    s = _scored("ZRH", "BUSINESS", "aeroplan", "JFK", 60000, 3000)
    monkeypatch.setattr(deal_finder.award_trips, "fetch",
                        lambda *a, **k: (_ for _ in ()).throw(deal_finder.award_trips.LookupFailed("429")))
    deal_finder.attach_trips([s], {})
    assert s.trip_unverified is True and s.trip is None
    assert deal_finder.still_bookable(s, {"aeroplan"}) is True
    assert s.to_dict()["trip_unverified"] is True


def test_top_list_is_not_filled_by_one_program():
    leaders = []
    for i in range(10):
        s = _scored("D%d" % i, "BUSINESS", "united", "EWR", 88000, 3000 + i)
        leaders.append(s)
    for i in range(3):
        s = _scored("E%d" % i, "BUSINESS", "aeroplan", "JFK", 60000, 2000 + i)
        leaders.append(s)
    leaders.sort(key=lambda s: -s.surplus)
    picked = deal_finder.pick_top(leaders, top=10, min_economy=0)
    assert sum(1 for s in picked if s.c.source == "united") == deal_finder.MAX_PER_PROGRAM
    assert any(s.c.source == "aeroplan" for s in picked)


def test_estimate_drift_summarises_error_against_real_fares():
    assert deal_finder.estimate_drift([]) == {}
    d = deal_finder.estimate_drift([0.05, 0.10, 0.20, 0.30, 1.00])
    assert d == {"n": 5, "median_pct": 20.0, "p90_pct": 100.0}


def test_live_lookups_record_how_far_off_the_estimate_was(monkeypatch):
    s = _scored("LIS", "ECONOMY", "flyingblue", "JFK", 20000, 1.0)
    s.cash = s.cpp = s.surplus = None
    s.est = fare_model.Estimate(400.0, 0.3, 0, "model")
    s.p_great = 0.9
    monkeypatch.setattr(cash_quotes, "load", lambda: [])
    monkeypatch.setattr(cash_quotes, "get_quote",
                        lambda o, d, dt, cab, **k: cash_quotes.Quote(o, d, cab, dt, 500.0, None, "t",
                                                                    "2026-01-01T00:00:00Z"))
    stats = deal_finder.price_promising([s], max_lookups=5, log=lambda m: None)
    assert deal_finder.estimate_drift(stats["estimate_errors"]) == {"n": 1, "median_pct": 25.0, "p90_pct": 25.0}


def test_round_trip_price_survives_the_later_fare_rematch(monkeypatch):
    """Regression: attach_trips re-matched the one-way fare and wiped the cheaper
    round-trip valuation, inflating every CPP in the digest."""
    s = _scored("CPT", "BUSINESS", "flyingblue", "JFK", 115000, 5808)
    s.quote = cash_quotes.Quote("JFK", "CPT", "BUSINESS", s.c.date, 5808.0, None, "test",
                                "2026-09-23T00:00:00Z", offers=[[5808.0, 1, "AF"]])
    s.one_way_cash = 5808.0
    monkeypatch.setattr(deal_finder.flight_search, "search_round_trip_offers",
                        lambda *a, **k: [_RT(6954.0, 1)])
    from datetime import date
    deal_finder.apply_round_trip(s, {}, today=date(2026, 9, 23))
    assert s.cash == 3477.0 and "round trip" in s.cash_basis
    monkeypatch.setattr(deal_finder.award_trips, "fetch", lambda *a, **k: _trip(nonstop=False, stops=1))
    deal_finder.attach_trips([s], {})
    assert s.cash == 3477.0, "the round-trip valuation must survive the fare re-match"
    assert s.cpp == pytest.approx((3477.0 - 50.0) / 115000 * 100)


def test_a_promoted_leader_is_verified_before_being_reported(monkeypatch):
    """Regrouping can promote a deal the first verification pass never saw."""
    leader = _scored("TPE", "BUSINESS", "united", "EWR", 110000, 4000)
    backup = _scored("TPE", "BUSINESS", "united", "JFK", 110000, 3500)
    leader.c.id, backup.c.id = "leader", "backup"
    leader.trip = None
    checked = []

    def _fetch(aid, cabin, points, **k):
        checked.append(points)
        return None if len(checked) == 1 else _trip()

    monkeypatch.setattr(deal_finder.award_trips, "fetch", _fetch)
    out = deal_finder.verify_leaders([leader, backup], [leader], None, {}, {"united"}, round_trip=False)
    assert [s.c.origin for s in out] == ["JFK"]  # unverified leader dropped, backup checked and kept
    assert len(checked) == 2


def test_shortlist_is_repriced_on_its_own_date_not_a_borrowed_one(monkeypatch):
    """Reported deals are selected because their fare came in high, and most were
    priced from a nearby date; re-checking found all 9 sampled deals cheaper."""
    asked = []

    def _quote(origin, dest, date_str, cabin, allow_approx=True, **k):
        asked.append(allow_approx)
        return cash_quotes.Quote(origin, dest, cabin, date_str, 1190.0, None, "test",
                                 "2026-09-23T00:00:00Z", offers=[[1190.0, 1, "AT"]])

    monkeypatch.setattr(cash_quotes, "get_quote", _quote)
    s = _scored("CMN", "BUSINESS", "flyingblue", "JFK", 60000, 3685)
    stats = deal_finder.reprice_fresh([s], log=lambda m: None)
    assert asked == [False]  # never a borrowed quote
    assert stats == {"repriced": 1, "changed": 1, "failed": 0, "retried": 0}
    assert s.cash == 1190.0 and s.cpp == pytest.approx((1190.0 - 50.0) / 60000 * 100)


def _puj_store(monkeypatch, google_prices):
    """Oct 18: JFK-PUJ (Nov 9) was emailed at $229 from a quote saved on Oct 16; Google
    said $154 twenty minutes after the run. `google_prices` feeds the fake lookups."""
    import flight_search
    now = datetime(2026, 10, 18, 12, 50, tzinfo=timezone.utc)
    monkeypatch.setattr(cash_quotes, "_now", lambda: now)
    cash_quotes.save([{"origin": "JFK", "dest": "PUJ", "cabin": "ECONOMY", "date": "2026-11-09",
                       "price_usd": 229.0, "nonstop_price_usd": 229.0, "provider": "fast-flights",
                       "fetched_at": "2026-10-16T13:32:51Z", "offers": [[229.0, 0, "AA"]]}])
    asked, prices = [], list(google_prices)

    def _search(origin, dest, date_str, cabin, max_results=5):
        asked.append((origin, dest, date_str))
        p = prices.pop(0)
        return [flight_search.FlightOffer(p, cabin, 300, [], [])] if p else []

    monkeypatch.setattr(flight_search, "search_cash_price", _search)
    s = _scored("PUJ", "ECONOMY", "jetblue", "JFK", 5000, 229.0, date="2026-11-09")
    return s, asked


def test_fresh_repricing_asks_google_again_for_a_quote_from_an_earlier_run(monkeypatch):
    s, asked = _puj_store(monkeypatch, [154.0])
    stats = deal_finder.reprice_fresh([s], log=lambda m: None)
    assert asked == [("JFK", "PUJ", "2026-11-09")]
    assert s.cash == 154.0 and stats["changed"] == 1


def test_fresh_repricing_reuses_a_quote_from_this_run(monkeypatch):
    s, asked = _puj_store(monkeypatch, [])
    q = cash_quotes.load()
    q[0]["fetched_at"] = "2026-10-18T12:44:00Z"  # priced six minutes ago, in this run
    cash_quotes.save(q)
    deal_finder.reprice_fresh([s], log=lambda m: None)
    assert asked == [] and s.cash == 229.0


def test_an_empty_fresh_answer_does_not_erase_the_saved_fare(monkeypatch):
    monkeypatch.setattr(deal_finder, "FRESH_RETRY_PAUSE_S", 0)
    s, asked = _puj_store(monkeypatch, [None, None])  # empty, and empty again on the retry
    stats = deal_finder.reprice_fresh([s], log=lambda m: None)
    assert asked and stats["failed"] == 1
    assert [q["price_usd"] for q in cash_quotes.load()] == [229.0]


def test_repricing_keeps_a_cheaper_round_trip(monkeypatch):
    s = _scored("ZRH", "BUSINESS", "aeroplan", "JFK", 60000, 3000)
    s.round_trip_half, s.rt_stay_nights = 1500.0, 7
    monkeypatch.setattr(cash_quotes, "get_quote",
                        lambda o, d, dt, cab, **k: cash_quotes.Quote(o, d, cab, dt, 2800.0, None, "t",
                                                                    "2026-09-23T00:00:00Z",
                                                                    offers=[[2800.0, 1, "LX"]]))
    deal_finder.reprice_fresh([s], log=lambda m: None)
    assert s.cash == 1500.0 and "round trip" in s.cash_basis


def test_exploration_prices_routes_the_model_knows_least(monkeypatch):
    """Without this, the gate only ever prices what the model already likes, so it
    never learns where it is wrong."""
    known = _scored("LIS", "ECONOMY", "flyingblue", "JFK", 20000, 1.0)
    unknown = _scored("NBO", "BUSINESS", "united", "EWR", 88000, 1.0)
    for s in (known, unknown):
        s.cash = s.cpp = s.surplus = None
        s.p_great = 0.0  # both would be skipped by the normal gate
    unknown.est = fare_model.Estimate(2000.0, 0.45, 0, "model")
    known.est = fare_model.Estimate(400.0, 0.10, 3, "route")
    asked = []
    monkeypatch.setattr(cash_quotes, "load", lambda: [
        {"origin": "JFK", "dest": "LIS", "cabin": "ECONOMY",
         "fetched_at": deal_finder.datetime.now(deal_finder.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}])
    monkeypatch.setattr(cash_quotes, "get_quote", lambda o, d, dt, cab, **k: asked.append(d) or
                        cash_quotes.Quote(o, d, cab, dt, 1500.0, None, "t", "2026-09-23T00:00:00Z"))
    stats = deal_finder.price_promising([known, unknown], max_lookups=4, log=lambda m: None)
    assert asked == ["NBO"]  # LIS was quoted recently; NBO is the unknown cell
    assert stats["explore_live"] == 1


def test_record_history_keeps_the_cheapest_per_route_month(tmp_path):
    import award_history
    import award_scanner
    path = str(tmp_path / "hist.json")

    def cand(points, date_str):
        return award_scanner.AwardCandidate(id="i", source="aeroplan", program="Air Canada Aeroplan",
                                            origin="JFK", dest="ZRH", date=date_str, cabin="BUSINESS",
                                            points=points, taxes=50.0, taxes_currency="USD", seats=1,
                                            direct=True, airlines="LX", distance=3900, updated_at="")
    hist = award_history.record([cand(70000, "2027-03-04"), cand(60000, "2027-03-19"),
                                       cand(90000, "2027-04-02")], path=path)
    today = list(hist)[0]
    assert hist[today]["aeroplan|JFK|ZRH|BUSINESS|2027-03"] == 60000
    assert hist[today]["aeroplan|JFK|ZRH|BUSINESS|2027-04"] == 90000
    award_history.record([cand(55000, "2027-03-10")], path=path)  # rerun same day keeps the min
    assert award_history.record([], path=path)[today]["aeroplan|JFK|ZRH|BUSINESS|2027-03"] == 55000


def test_history_only_records_changes(tmp_path):
    import award_history
    import award_scanner
    path = str(tmp_path / "hist.json")
    c = award_scanner.AwardCandidate(id="i", source="united", program="United MileagePlus", origin="EWR",
                                     dest="LIS", date="2027-05-04", cabin="BUSINESS", points=88000,
                                     taxes=10.0, taxes_currency="USD", seats=1, direct=True, airlines="UA",
                                     distance=3400, updated_at="")
    award_history.record([c], path=path)
    import json
    with open(path) as f:
        hist = json.load(f)
    day = list(hist)[0]
    hist["2020-01-01"] = hist.pop(day)  # pretend yesterday recorded the same price
    with open(path, "w") as f:
        json.dump(hist, f)
    again = award_history.record([c], path=path)
    assert again[list(again)[-1]] == {}, "an unchanged price should not be recorded again"


def test_health_warnings_fire_on_a_useless_run():
    msgs = []
    deal_finder._warn_on_health({"live": 10, "watch_live": 0, "explore_live": 0, "no_fare": 6,
                                 "skipped_low_p": 5000}, {"rows": 1000, "stale": 400}, 100, msgs.append)
    joined = " ".join(msgs)
    assert "returned no fare" in joined and "per-run limit" in joined and "freshness limit" in joined


def test_route_history_percentile_and_ranking(tmp_path, monkeypatch):
    import award_history
    path = str(tmp_path / "h.json")
    hist = {}
    for i in range(20):  # 20 days at 90k, then today's 60k award
        hist[f"2026-09-{i + 1:02d}"] = {"aeroplan|JFK|ZRH|BUSINESS|2027-03": 90000} if i == 0 else {}
    award_history._write_atomic(path, hist)
    ser = award_history.series(award_history.load(path), window_days=3650)
    pct, days = award_history.percentile(ser, "aeroplan|JFK|ZRH|BUSINESS|2027-03", 60000)
    assert pct == 1.0 and days == 20  # cheapest it has ever been here
    assert award_history.percentile(ser, "aeroplan|JFK|ZRH|BUSINESS|2027-03", 120000)[0] == 0.0
    assert award_history.percentile(ser, "unknown|key|x|y|2027-03", 1000) == (None, 0)

    cheap = _scored("ZRH", "BUSINESS", "aeroplan", "JFK", 60000, 3000)
    usual = _scored("ZRH", "BUSINESS", "aeroplan", "JFK", 60000, 3000)
    cheap.history_pct, cheap.history_days = 1.0, 20
    usual.history_pct, usual.history_days = 0.2, 20
    assert cheap.rank_value > usual.rank_value


def test_return_leg_is_paired_from_the_same_scan():
    out = _scored("ZRH", "BUSINESS", "aeroplan", "JFK", 60000, 3000, date="2027-03-10")
    back_early = _scored("JFK", "BUSINESS", "aeroplan", "ZRH", 70000, 3000, date="2027-03-11")  # too soon
    back_good = _scored("JFK", "BUSINESS", "aeroplan", "ZRH", 65000, 3000, date="2027-03-18")
    back_other = _scored("JFK", "BUSINESS", "united", "ZRH", 50000, 3000, date="2027-03-18")  # other program
    assert deal_finder.attach_return_options([out], [back_early, back_good, back_other]) == 1
    assert out.return_option["points"] == 65000
    assert out.return_option["round_trip_points"] == 125000


def test_source_drop_and_stale_training_warnings():
    msgs = []
    deal_finder._warn_on_source_drop({"per_source": {"aeroplan": 100}},
                                     {"scan": {"per_source": {"aeroplan": 5000}}}, msgs.append)
    deal_finder._warn_on_stale_training([{"at": "2020-01-01T00:00:00Z"}] * 300, msgs.append)
    joined = " ".join(msgs)
    assert "aeroplan returned" in joined and "last two weeks" in joined


# ── published deals must say what was and wasn't checked ─────────────────────
def test_unverified_deal_is_flagged_and_ranked_below_a_checked_one():
    """A leader the verification loop never reached used to publish silently: no
    flights, no seat count, and a stop count guessed from seats.aero's `direct`
    flag."""
    unchecked = _scored("VIE", "BUSINESS", "united", "JFK", 88000, 4700)
    checked = _scored("VIE", "BUSINESS", "united", "JFK", 88000, 4700)
    checked.trip = award_trips.TripInfo(
        flights=["LX17 JFK-ZRH"], connections=[], duration_min=500, departs_at="", arrives_at="",
        leg_cabins=["business"], mixed_cabin=False, lower_cabin_legs=[], carriers="Swiss",
        booking_url=None, booking_label=None, other_itineraries=0, airport_changes=[], stops=0,
        nonstop=True, seats=2, current_points=88000, price_matches=True)

    assert unchecked.unverified is True and checked.unverified is False
    assert unchecked.rank_value < checked.rank_value
    assert any("couldn't confirm the flights" in n for n in unchecked.rank_notes)
    assert not any("couldn't confirm" in n for n in checked.rank_notes)
    assert unchecked.to_dict()["unverified"] is True


def test_age_is_the_same_number_everywhere():
    """The chip read the value rounded to one decimal and the note read the raw
    float, so one card said "6 days ago" and "7 days ago" at once."""
    s = _scored("PLS", "ECONOMY", "american", "JFK", 10000, 310)
    s.c.updated_at = (datetime.now(timezone.utc) - timedelta(days=6, hours=12)).strftime("%Y-%m-%dT%H:%M:%SZ")
    d = s.to_dict()
    assert d["age_shown"] == 6
    assert f"last confirmed {d['age_shown']} days ago" in "; ".join(s.rank_notes)


def test_zero_taxes_becomes_a_labelled_estimate_not_free():
    """seats.aero reports $0 for some programs and $0 is never real -- 0 of 337 real
    bookings carried it. Left at zero it inflates CPP, always in the deal's favour."""
    table = {"curated": {"turkish|BUSINESS": {"usd": 219.0, "note": "published figure"}}}
    usd, basis = award_taxes.estimate("turkish", "BUSINESS", table)
    assert usd == 219.0 and "published" in basis

    s = _scored("IST", "BUSINESS", "turkish", "EWR", 65000, 2000)
    s.taxes_usd, s.taxes_basis = 219.0, "published figure"
    assert s.taxes_estimated is True and s.taxes_unknown is False
    assert any("estimated $219" in n for n in s.rank_notes)

    # Nothing to estimate from: say so rather than showing a confident $0.
    blank = _scored("XXX", "BUSINESS", "nowhere", "EWR", 65000, 2000)
    blank.taxes_usd, blank.taxes_basis = 0.0, ""
    assert blank.taxes_unknown is True and blank.taxes_estimated is False
    assert any("reported no taxes" in n for n in blank.rank_notes)
    assert award_taxes.estimate("nowhere", "BUSINESS", {"learned": {}, "curated": {}})[0] is None


def test_cash_basis_says_why_the_one_way_fare_was_used():
    priced = _scored("VIE", "BUSINESS", "united", "JFK", 88000, 4000)
    priced.round_trip_half = 5000.0  # a round trip was priced and came in higher
    deal_finder._finalize_cash(priced)
    assert "cheaper than half a" in priced.cash_basis and priced.cash == 4000

    missing = _scored("VIE", "BUSINESS", "united", "JFK", 88000, 4000)
    missing.rt_unavailable = True
    deal_finder._finalize_cash(missing)
    assert "no round trip could be priced" in missing.cash_basis

    unchecked = _scored("VIE", "BUSINESS", "united", "JFK", 88000, 4000)
    deal_finder._finalize_cash(unchecked)
    assert "no round trip checked" in unchecked.cash_basis


def test_same_route_on_nearby_dates_is_valued_at_one_fare():
    """EWR-IST business published twice a day apart at $2,006 and $3,536: the card
    that drew the higher fare looked like the better deal."""
    cheap = _scored("IST", "BUSINESS", "turkish", "EWR", 65000, 2006, date="2027-04-12")
    dear = _scored("IST", "BUSINESS", "turkish", "EWR", 65000, 3536, date="2027-04-11")
    far = _scored("IST", "BUSINESS", "turkish", "EWR", 65000, 3536, date="2027-09-11")  # another season

    assert deal_finder.reconcile_fares([cheap, dear, far], log=lambda *a: None) == 1
    assert dear.cash == 2006 and dear.cpp == cheap.cpp
    assert dear.fare_reconciled and "priced lower" in dear.cash_basis
    assert far.cash == 3536 and not far.fare_reconciled  # months apart: different fares are real


def test_one_award_gets_one_card_across_sections():
    held_deal = _scored("GCM", "ECONOMY", "american", "JFK", 10000, 314)
    watched = _scored("IST", "BUSINESS", "turkish", "EWR", 65000, 2006, date="2027-04-12")
    same_award_later = _scored("IST", "BUSINESS", "turkish", "EWR", 65000, 2006, date="2027-04-11")
    also_held = _scored("GCM", "ECONOMY", "american", "JFK", 10000, 314, date="2027-02-02")
    other = _scored("ZRH", "BUSINESS", "aeroplan", "JFK", 60000, 3000)

    watch = [{"label": "Turkey", "deals": [(watched, watched.to_dict()), (also_held, also_held.to_dict())]}]
    ranked = deal_finder.dedupe_sections([held_deal], watch, [same_award_later, other])

    assert [s.c.dest for s in ranked] == ["ZRH"]  # the repeat of IST is dropped
    assert [s.c.dest for s, _ in watch[0]["deals"]] == ["IST"]  # GCM already shown under held miles


def test_leaders_are_checked_before_publishing_even_when_passes_run_out(monkeypatch):
    """Every demoted leader promotes a fresh one, so the loop can hit its pass limit
    with leaders still unchecked. Those used to publish anyway, with no flights, no
    seat count and a stop count guessed from seats.aero's `direct` flag: half of one
    real digest's top deals had never been re-checked."""
    fetched = []

    def _fetch(award_id, cabin, points):
        fetched.append(award_id)
        gone = award_id in ("a0", "a1")  # repriced since the scan -> demoted
        return award_trips.TripInfo(
            flights=["XX1"], connections=[], duration_min=400, departs_at="", arrives_at="",
            leg_cabins=["business"], mixed_cabin=False, lower_cabin_legs=[], carriers="XX",
            booking_url=None, booking_label=None, other_itineraries=0, airport_changes=[],
            stops=0, nonstop=True, seats=3, current_points=points, price_matches=not gone)

    monkeypatch.setattr(deal_finder.award_trips, "fetch", _fetch)
    dests = ["ZRH", "FRA", "CAI", "LIS"]
    scored = [_scored(d, "BUSINESS", "aeroplan", "JFK", 60000, 3000 - i * 50)
              for i, d in enumerate(dests)]
    for i, s in enumerate(scored):
        s.c.id = f"a{i}"

    # Budget covers two leaders; demoting both promotes two that no pass reached.
    leaders = deal_finder.verify_leaders(scored, scored[:2], rt_cache=None, trip_cache={},
                                         sources_reporting_seats=set(), round_trip=False,
                                         max_passes=1)
    assert fetched == ["a0", "a1", "a2", "a3"]
    assert [s.c.dest for s in leaders] == ["CAI", "LIS"]  # the demoted pair is gone
    assert all(not s.unverified for s in leaders)


def test_the_final_pass_still_drops_awards_that_are_gone(monkeypatch):
    """The last-chance pass must apply the same gone/repriced/sold-out filter as the
    loop, or it publishes exactly the awards it was added to check."""
    def _fetch(award_id, cabin, points):
        gone = award_id != "a3"  # everything but LIS has repriced since the scan
        return award_trips.TripInfo(
            flights=["XX1"], connections=[], duration_min=400, departs_at="", arrives_at="",
            leg_cabins=["business"], mixed_cabin=False, lower_cabin_legs=[], carriers="XX",
            booking_url=None, booking_label=None, other_itineraries=0, airport_changes=[],
            stops=0, nonstop=True, seats=3, current_points=points, price_matches=not gone)

    monkeypatch.setattr(deal_finder.award_trips, "fetch", _fetch)
    scored = [_scored(d, "BUSINESS", "aeroplan", "JFK", 60000, 3000 - i * 50)
              for i, d in enumerate(["ZRH", "FRA", "CAI", "LIS"])]
    for i, s in enumerate(scored):
        s.c.id = f"a{i}"

    leaders = deal_finder.verify_leaders(scored, scored[:2], rt_cache=None, trip_cache={},
                                         sources_reporting_seats=set(), round_trip=False,
                                         max_passes=1)
    assert [s.c.dest for s in leaders] == ["LIS"]


def test_dedupe_keeps_the_more_valuable_card_not_whichever_section_ran_first():
    """Sections group independently and can land on different dates for the same
    award. Claiming by section order dropped a $1,817 deal to keep an $867 one."""
    better = _scored("IST", "BUSINESS", "turkish", "EWR", 65000, 3000, date="2027-04-01")
    worse = _scored("IST", "BUSINESS", "turkish", "EWR", 65000, 2100, date="2027-08-01")
    watch = [{"label": "Turkey", "deals": [(worse, worse.to_dict())]}]

    ranked = deal_finder.dedupe_sections([], watch, [better])

    assert ranked == [better] and watch[0]["deals"] == []
    assert "2027-08-01" in better.other_dates  # the loser survives as another date


def test_verification_spends_calls_on_what_gets_published(monkeypatch):
    """Verify-then-pick spent a lookup on every runner-up (~213 calls to publish ~34
    cards) and still shipped unchecked deals. Pick-then-verify checks the selection
    and backfills only what drops out."""
    fetched = []
    gone = {"ZRH", "FRA"}  # the first picks have repriced since the scan

    def _fetch(award_id, cabin, points):
        fetched.append(award_id)
        return award_trips.TripInfo(
            flights=["XX1"], connections=[], duration_min=400, departs_at="", arrives_at="",
            leg_cabins=["business"], mixed_cabin=False, lower_cabin_legs=[], carriers="XX",
            booking_url=None, booking_label=None, other_itineraries=0, airport_changes=[],
            stops=0, nonstop=True, seats=3, current_points=points,
            price_matches=award_id.split(":")[0] not in gone)

    monkeypatch.setattr(deal_finder.award_trips, "fetch", _fetch)
    dests = ["ZRH", "FRA", "CAI", "LIS", "ATH", "MAD", "LIM", "GIG", "NBO", "CPT"]
    scored = [_scored(d, "BUSINESS", "aeroplan", "JFK", 60000, 3000 - i * 20)
              for i, d in enumerate(dests)]
    for s in scored:
        s.c.id = f"{s.c.dest}:id"

    published = deal_finder.verify_selection(
        scored, lambda ls: ls[:3], rt_cache=None, trip_cache={},
        sources_reporting_seats=set(), round_trip=False)

    assert len(published) == 3
    assert all(not s.unverified for s in published)  # nothing unchecked reaches the reader
    assert not any(s.c.dest in gone for s in published)  # the repriced pair is out
    # 3 picked + 2 backfills, not a lookup for all ten.
    assert len(fetched) == 5


def test_ultra_long_haul_detours_are_flagged_as_slow():
    """A pure ratio is blind on ultra-long-haul: 1.8x a 17-hour flight allows a
    30-hour trip, so EWR-HKG via Lome and Addis Ababa (28h10m) passed unflagged."""
    def _trip(minutes):
        return award_trips.TripInfo(
            flights=["ET515"], connections=["LFW", "ADD"], duration_min=minutes,
            departs_at="", arrives_at="", leg_cabins=["business"], mixed_cabin=False,
            lower_cabin_legs=[], carriers="ET", booking_url=None, booking_label=None,
            other_itineraries=0, airport_changes=[], stops=2, nonstop=False, seats=2,
            current_points=110000, price_matches=True)

    hkg = _scored("HKG", "BUSINESS", "united", "EWR", 110000, 3700)
    hkg.c.distance = 8050  # ~16.9h nonstop
    hkg.trip = _trip(28 * 60 + 10)
    assert hkg.slow is True
    assert any("slower than flying direct" in n for n in hkg.rank_notes)

    # A long flight with one sane connection is not "slow": EWR-DXB via Cairo.
    dxb = _scored("DXB", "BUSINESS", "aeroplan", "EWR", 90000, 3100)
    dxb.c.distance = 6800  # ~14.3h nonstop
    dxb.trip = _trip(18 * 60)
    assert dxb.slow is False

    # Short hop: one connection may add a few hours without being called slow.
    pls = _scored("PLS", "ECONOMY", "american", "JFK", 10000, 310)
    pls.c.distance = 1300
    pls.trip = _trip(7 * 60)
    assert pls.slow is False


def test_one_bad_quote_does_not_drag_a_whole_route_down():
    """Reconciliation takes the cheapest nearby fare, so a single bad scrape would
    otherwise re-value every date on the route against a price that isn't real."""
    normal = [_scored("IST", "BUSINESS", "turkish", "EWR", 65000, 2000,
                      date=f"2027-04-{d:02d}") for d in (10, 11, 12)]
    bad = _scored("IST", "BUSINESS", "turkish", "EWR", 65000, 200, date="2027-04-13")

    deal_finder.reconcile_fares(normal + [bad], log=lambda *a: None)

    assert all(s.cash == 2000 for s in normal)  # the $200 outlier is ignored
    assert bad.cash == 200  # ...but the outlier keeps its own (low) value


def test_the_tax_table_learns_from_each_scan(tmp_path, monkeypatch):
    """Surcharges change, so the table tracks what this account's scans actually
    see rather than a number typed in once."""
    monkeypatch.setattr(award_taxes, "TAXES_PATH", str(tmp_path / "taxes.json"))
    cands = [_scored("IST", "BUSINESS", "turkish", "EWR", 65000, 2000).c for _ in range(6)]
    for i, c in enumerate(cands):
        c.taxes, c.taxes_currency = 200.0 + i, "USD"

    data = award_taxes.learn(cands, {"learned": {}, "curated": {}})
    award_taxes.save(data)

    usd, basis = award_taxes.estimate("turkish", "BUSINESS", award_taxes.load())
    assert usd == 202.5 and "6 awards" in basis  # median of 200..205
    assert "turkish" not in basis  # the program's name, never the seats.aero slug

    # A business award must never inherit an economy median: surcharges scale with
    # cabin, and a borrowed figure can turn a Skip into a Book.
    assert award_taxes.estimate("turkish", "ECONOMY", award_taxes.load())[0] is None

    # Too few observations to trust: the curated figure still wins.
    thin = award_taxes.learn(cands[:2], {"learned": {}, "curated": {
        "turkish|BUSINESS": {"usd": 219.0, "note": "published figure"}}})
    assert award_taxes.estimate("turkish", "BUSINESS", thin)[0] == 219.0


def test_return_legs_scan_the_way_back(monkeypatch):
    """The main scan only asks for departures FROM your origins, so the return
    direction was never in it -- yet every card said no return was "found in this
    scan", as though we had looked."""
    out = _scored("ZRH", "BUSINESS", "aeroplan", "JFK", 60000, 3000, date="2027-03-10")
    seen = {}

    def _scan(cfg, **kw):
        seen.update(cfg)
        back = _scored("JFK", "BUSINESS", "aeroplan", "ZRH", 65000, 3000, date="2027-03-18")
        return [back.c], {"calls": 9, "quota_exhausted": False, "truncated": []}

    monkeypatch.setattr(deal_finder.award_scanner, "scan", _scan)
    monkeypatch.setattr(deal_finder.award_scanner, "remaining_calls", lambda *a, **k: 900)

    cands, covered = deal_finder.scan_return_legs([out], {"origins": ["JFK", "EWR"]}, log=lambda *a: None)
    assert covered is True
    assert seen["origins"] == ["ZRH"] and seen["destinations"] == ["JFK", "EWR"]  # scanned backwards
    assert seen["start_date"] == "2027-03-13" and seen["end_date"] == "2027-03-31"

    assert deal_finder.attach_return_options([out], [], cands) == 1
    assert out.return_option["round_trip_points"] == 125000


def test_return_scan_is_skipped_when_the_quota_is_low():
    """It costs tens of calls; the digest matters more than the extra detail."""
    out = _scored("ZRH", "BUSINESS", "aeroplan", "JFK", 60000, 3000)
    import unittest.mock as m
    with m.patch.object(deal_finder.award_scanner, "remaining_calls", lambda *a, **k: 20):
        assert deal_finder.scan_return_legs([out], {"origins": ["JFK"]}, log=lambda *a: None) == ([], False)


def test_a_failed_lookup_does_not_kill_the_whole_run(tmp_path, monkeypatch):
    """trip_cache holds TripInfo | None | "failed" | the __stop__ sentinel, and the
    truthy ones raised AttributeError in a log line that runs BEFORE the email and
    before the digest is written: one flaky lookup out of ~250 threw away the run."""
    import test_run_end_to_end as E
    awards = [E._award("ZRH", "BUSINESS", "aeroplan", 60000, 60),
              E._award("LIS", "ECONOMY", "flyingblue", 20000, 90)]
    E._fake_pipeline(tmp_path, monkeypatch, awards)
    monkeypatch.setattr(deal_finder.award_trips, "fetch",
                        lambda *a, **k: (_ for _ in ()).throw(award_trips.LookupFailed("network")))

    out = deal_finder.run(max_lookups=10, top=5, send_email=False, log=lambda m: None)
    assert "top" in out  # the run completed and the digest was written


def test_running_out_of_budget_flags_deals_instead_of_deleting_them(monkeypatch):
    """The budget path returned before marking the award checked, so still_bookable
    saw trip=None and called it gone -- silently emptying sections rather than
    publishing them with "flights and seats not confirmed"."""
    monkeypatch.setattr(deal_finder, "MAX_TRIP_LOOKUPS", 1)
    calls = []

    def _fetch(aid, cabin, points):
        calls.append(aid)
        return award_trips.TripInfo(
            flights=["XX1"], connections=[], duration_min=400, departs_at="", arrives_at="",
            leg_cabins=["business"], mixed_cabin=False, lower_cabin_legs=[], carriers="XX",
            booking_url=None, booking_label=None, other_itineraries=0, airport_changes=[],
            stops=0, nonstop=True, seats=2, current_points=points, price_matches=True)

    monkeypatch.setattr(deal_finder.award_trips, "fetch", _fetch)
    scored = [_scored(d, "BUSINESS", "aeroplan", "JFK", 60000, 3000 - i * 20)
              for i, d in enumerate(["ZRH", "FRA", "CAI"])]
    for s in scored:
        s.c.id = f"{s.c.dest}:id"

    published = deal_finder.verify_selection(
        scored, lambda ls: ls[:3], rt_cache=None, trip_cache={},
        sources_reporting_seats=set(), round_trip=False)

    assert len(calls) == 1  # budget spent
    assert len(published) == 3  # ...and nothing was deleted for lacking a lookup
    assert sum(1 for s in published if s.unverified) == 2  # the rest are flagged


def test_a_reconciled_fare_loses_its_label_when_the_real_fare_replaces_it():
    """_apply_quote overwrites one_way_cash with this date's own fare, undoing the
    reconciliation -- the label used to survive, so the card claimed a cheaper
    nearby fare while showing the dearer one."""
    s = _scored("VIE", "BUSINESS", "united", "EWR", 88000, 3485)
    s.fare_reconciled = True
    deal_finder._apply_quote(s, cash_quotes.Quote("EWR", "VIE", "BUSINESS", s.c.date,
                                                  3485.0, None, "test", ""))
    assert s.fare_reconciled is False
    assert "priced lower" not in s.cash_basis


def test_dedupe_does_not_leave_a_duplicate_in_the_held_section():
    """keep()'s answer was thrown away for held miles, so when a watchlist card for
    the same program/route/cabin outranked the held one, BOTH were published."""
    held_card = _scored("CUN", "ECONOMY", "jetblue", "EWR", 4700, 185, date="2026-12-15")
    better_watch = _scored("CUN", "ECONOMY", "jetblue", "EWR", 4700, 400, date="2026-12-20")
    watch = [{"label": "Cancún", "deals": [(better_watch, better_watch.to_dict())]}]
    held = [held_card]

    ranked = deal_finder.dedupe_sections(held, watch, [])

    published = held + [s for s, _ in watch[0]["deals"]] + ranked
    keys = [deal_finder._section_key(s) for s in published]
    assert len(keys) == len(set(keys)), "the same award was published twice"
    assert len(published) == 1 and published[0] is better_watch


def test_price_history_is_known_before_deals_are_chosen(tmp_path, monkeypatch):
    """rank_value reads history_pct, so computing it after selection left it None
    through every round: the nudge reordered an already-chosen set and never
    influenced which awards got a seats.aero lookup."""
    import test_run_end_to_end as E
    seen = []
    real_pick = deal_finder.pick_top

    def _spy(leaders, top, min_economy=5):
        seen.append([s.history_pct for s in leaders])
        return real_pick(leaders, top, min_economy)

    monkeypatch.setattr(deal_finder, "pick_top", _spy)
    monkeypatch.setattr(deal_finder.award_history, "percentile", lambda *a, **k: (0.9, 20))
    E._fake_pipeline(tmp_path, monkeypatch, [E._award("ZRH", "BUSINESS", "aeroplan", 60000, 60)])

    deal_finder.run(max_lookups=10, top=5, send_email=False, log=lambda m: None)

    assert seen, "pick_top never ran"
    assert any(p is not None for row in seen for p in row), "history was still unset at selection"


def test_an_interactive_page_cannot_spend_the_whole_daily_quota(monkeypatch):
    """One click on the roadmap preview shared the scheduled run's 1,000/day
    allowance with no ceiling of its own."""
    calls = []
    monkeypatch.setattr(deal_finder.award_trips, "fetch",
                        lambda aid, cabin, points: calls.append(aid) or award_trips.TripInfo(
                            flights=["XX1"], connections=[], duration_min=400, departs_at="",
                            arrives_at="", leg_cabins=["business"], mixed_cabin=False,
                            lower_cabin_legs=[], carriers="XX", booking_url=None,
                            booking_label=None, other_itineraries=0, airport_changes=[],
                            stops=0, nonstop=True, seats=2, current_points=points,
                            price_matches=True))
    scored = [_scored(f"D{i:02d}", "BUSINESS", "aeroplan", "JFK", 60000, 3000)
              for i in range(20)]
    for i, s in enumerate(scored):
        s.c.id = f"id{i}"

    cache: dict = {}
    deal_finder.attach_trips(scored, cache, budget=3)
    assert len(calls) == 3
    assert all(s.unverified for s in scored[3:])  # the rest are flagged, not deleted


def test_economy_and_premium_get_their_own_slots():
    """A business award is valued against a business fare, a median 3.9x the economy
    fare on the same route, so one dollar ranking always ends up all-premium."""
    premium = [_scored(f"P{i:02d}", "BUSINESS", "aeroplan", "JFK", 100000, 6000)
               for i in range(12)]
    economy = [_scored(f"E{i:02d}", "ECONOMY", "jetblue", "JFK", 12000, 500)
               for i in range(12)]

    picked = deal_finder.pick_top(premium + economy, top=10)

    n_prem = sum(1 for s in picked if deal_finder.is_premium(s))
    assert n_prem == 5 and len(picked) - n_prem == 5
    # Premium economy counts as a cabin you'd buy, not as "up front".
    assert deal_finder.is_premium(_scored("X", "PREMIUM_ECONOMY", "alaska", "JFK", 50000, 1800)) is False
    assert deal_finder.is_premium({"cabin": "FIRST"}) is True


def test_score_candidates_substitutes_an_estimate_for_zero_taxes(monkeypatch, tmp_path):
    """The production wiring, not just the properties. Deleting the substitution in
    score_candidates left every $0-tax award back at its inflated CPP with the whole
    suite green: Turkish business reads 3.08c at $0 against 2.74c at the real ~$219."""
    monkeypatch.setattr(award_taxes, "TAXES_PATH", str(tmp_path / "taxes.json"))
    award_taxes.save({"learned": {}, "curated": {
        "turkish|BUSINESS": {"usd": 219.0, "note": "published figure"}}})

    c = _scored("IST", "BUSINESS", "turkish", "EWR", 65000, 2000).c
    c.taxes, c.taxes_currency = 0.0, "USD"
    out = deal_finder.score_candidates([c], fare_model.FareModel())
    assert out, "the award was dropped instead of scored"
    s = out[0]
    assert s.taxes_usd == 219.0 and s.taxes_estimated is True
    assert "published figure" in s.taxes_basis

    # A program with no figure at all stays honestly unknown rather than free.
    c2 = _scored("GRU", "BUSINESS", "american", "JFK", 60000, 2000).c
    c2.taxes, c2.taxes_currency = 0.0, "USD"
    s2 = deal_finder.score_candidates([c2], fare_model.FareModel())[0]
    assert s2.taxes_usd == 0.0 and s2.taxes_unknown is True and s2.taxes_estimated is False


def test_an_unreadable_tax_table_is_never_overwritten(monkeypatch, tmp_path):
    """The workflow commits program_taxes.json, so writing a fresh table over one we
    couldn't read would permanently delete the curated figures seeded from 337 past
    bookings, and every zero-tax program would silently revert to $0."""
    path = tmp_path / "taxes.json"
    path.write_text('{"curated": {"turkish|BUSINESS": {"usd": 219.0}}, TRUNCATED')
    monkeypatch.setattr(award_taxes, "TAXES_PATH", str(path))

    with pytest.raises(award_taxes.Unreadable):
        award_taxes.load(strict=True)
    assert award_taxes.load() == {"learned": {}, "curated": {}}  # lenient for readers
    assert "219.0" in path.read_text()  # the file on disk is untouched


def test_the_tax_median_resists_one_bad_scrape(monkeypatch, tmp_path):
    """A mean would let a single mis-scraped row move the figure by hundreds."""
    monkeypatch.setattr(award_taxes, "TAXES_PATH", str(tmp_path / "taxes.json"))
    cands = [_scored("IST", "BUSINESS", "turkish", "EWR", 65000, 2000).c for _ in range(6)]
    for i, c in enumerate(cands):
        c.taxes, c.taxes_currency = (5000.0 if i == 0 else 200.0 + i), "USD"

    data = award_taxes.learn(cands, {"learned": {}, "curated": {}})
    usd = data["learned"]["turkish|BUSINESS"]["usd"]
    assert usd == 203.5  # median of 201..205 + one 5000 outlier
    assert usd < 300, "the mean would be ~1,002 here"


def test_a_partial_return_scan_does_not_claim_there_is_no_return():
    """A scan cut short by the quota or the page cap covered only some routes, so it
    can't support "no return award on these dates" on the ones it never reached."""
    out = _scored("ZRH", "BUSINESS", "aeroplan", "JFK", 60000, 3000, date="2027-03-10")

    for stats, expected in (({"calls": 9, "quota_exhausted": False, "truncated": []}, True),
                            ({"calls": 9, "quota_exhausted": True, "truncated": []}, False),
                            ({"calls": 9, "quota_exhausted": False, "truncated": ["aeroplan"]}, False)):
        import unittest.mock as m
        with m.patch.object(deal_finder.award_scanner, "scan", lambda cfg, **k: ([], stats)), \
             m.patch.object(deal_finder.award_scanner, "remaining_calls", lambda *a, **k: 900):
            _, covered = deal_finder.scan_return_legs([out], {"origins": ["JFK"]}, log=lambda *a: None)
        assert covered is expected


def test_verification_does_not_churn_through_the_quota(monkeypatch):
    """Settling the free round-trip checks first is worth ~half the seats.aero calls;
    nothing measured the lookup count, so removing the split stayed green."""
    lookups = []

    def _fetch(aid, cabin, points):
        lookups.append(aid)
        return award_trips.TripInfo(
            flights=["XX1"], connections=["ABC"], duration_min=900, departs_at="", arrives_at="",
            leg_cabins=[cabin.lower()], mixed_cabin=False, lower_cabin_legs=[], carriers="XX",
            booking_url=None, booking_label=None, other_itineraries=0, airport_changes=[],
            stops=1, nonstop=False, seats=2, current_points=points, price_matches=True)

    def _rt(origin, dest, dep, ret, cabin):
        # The round trip beats the one-way on most routes, which is what re-ranks
        # unchecked runners-up above whatever was just checked.
        seg = deal_finder.flight_search.FlightSegment(
            "X", "X1", origin, origin, f"{dep} 10:00", dest, dest, f"{dep} 20:00", 600, "XX")
        price = 3000 * (0.9 if dest < "M" else 1.6)
        return [deal_finder.flight_search.FlightOffer(price, cabin, 600, [seg], [], "t")]

    monkeypatch.setattr(deal_finder.award_trips, "fetch", _fetch)
    monkeypatch.setattr(deal_finder.flight_search, "search_round_trip_offers", _rt)
    scored = [_scored(d, "BUSINESS", "aeroplan", "JFK", 60000, 3000)
              for d in ["ZRH", "FRA", "CAI", "LIS", "ATH", "MAD", "LIM", "GIG", "NBO", "CPT"]]
    for s in scored:
        s.c.id = f"{s.c.dest}:id"

    published = deal_finder.verify_selection(
        scored, lambda ls: ls[:4], rt_cache={}, trip_cache={},
        sources_reporting_seats=set(), round_trip=True)

    assert len(published) == 4
    # One lookup per published card, plus a little slack for genuine churn. The
    # interleaved version spent roughly double.
    assert len(lookups) <= 6, f"spent {len(lookups)} lookups to publish 4 cards"


def test_no_round_trip_values_at_the_estimate_not_the_one_way_fare(monkeypatch):
    """Sep 27: Google answered 8 of 48 round-trip checks, and every other deal was
    valued at its full one-way fare, so six cleared bars they would have missed."""
    monkeypatch.setattr(deal_finder.flight_search, "search_round_trip_offers", lambda *a, **k: [])
    s = _scored("PLS", "ECONOMY", "jetblue", "JFK", 10000, 251, date="2026-11-13")
    from datetime import date
    assert deal_finder.apply_round_trip(s, {}, today=date(2026, 9, 27)) is False
    assert s.rt_unavailable and s.round_trip_half is None
    assert s.cash == pytest.approx(251 * deal_finder.RT_HALF_ESTIMATE_RATIO)
    assert "estimated" in s.cash_basis and "$251" in s.cash_basis
    assert s.cpp == pytest.approx((251 * deal_finder.RT_HALF_ESTIMATE_RATIO - 50) / 10000 * 100)


def test_retry_recovers_a_round_trip_that_failed_earlier(monkeypatch):
    from datetime import date, timedelta
    depart = (date.today() + timedelta(days=40)).isoformat()
    s = _scored("CPT", "BUSINESS", "united", "EWR", 88000, 5428, date=depart)
    answers = iter([[], [_RT(6424.0, 2)]])
    monkeypatch.setattr(deal_finder.flight_search, "search_round_trip_offers",
                        lambda *a, **k: next(answers))
    cache: dict = {}
    deal_finder.apply_round_trip(s, cache)
    assert s.rt_unavailable
    stats = deal_finder.retry_round_trips([s], cache, log=lambda m: None, pause_s=0)
    assert stats == {"retried": 1, "recovered": 1}
    assert not s.rt_unavailable and s.cash == 3212.0 and "round trip" in s.cash_basis


def test_rt_outage_note_only_when_most_deals_are_estimated():
    ok = [{"rt_unavailable": False}] * 3 + [{"rt_unavailable": True}]
    assert deal_finder.rt_outage_note(ok) is None
    note = deal_finder.rt_outage_note([{"rt_unavailable": True}] * 3 + [{"rt_unavailable": False}])
    assert note and "3 of these 4" in note


def test_group_leader_is_the_option_needing_fewer_card_points(monkeypatch):
    """EWR-VIE: United 88k beat Aeroplan 75k, both from Chase, because United's miles
    are 'normally worth' less -- a ranking artifact that cost 20,000 more Chase points."""
    import dataclasses
    import funding
    monkeypatch.setattr(funding, "active_bonus", lambda *a, **k: None)
    funding._cheapest_transfer.cache_clear()
    united = _scored("VIE", "BUSINESS", "united", "EWR", 88000, 3500)
    aeroplan = _scored("VIE", "BUSINESS", "aeroplan", "EWR", 75000, 3300)
    united.c = dataclasses.replace(united.c, program="United MileagePlus")
    aeroplan.c = dataclasses.replace(aeroplan.c, program="Air Canada Aeroplan")
    for s in (united, aeroplan):
        deal_finder._finalize_cash(s)
    # On each program's own baseline United looks better...
    assert united.surplus > aeroplan.surplus
    # ...but in the Chase points you'd actually transfer, Aeroplan is.
    (leader,) = deal_finder.group_leaders([united, aeroplan])
    assert leader is aeroplan and any("United" in a for a in leader.alternatives)
    funding._cheapest_transfer.cache_clear()


def test_return_note_flags_a_lopsided_pairing():
    s = _scored("ANU", "ECONOMY", "american", "JFK", 9500, 308)
    assert "11x" in deal_finder._return_note(s, 100000, 64)
    assert "fees" in deal_finder._return_note(s, 9500, 1015)
    assert deal_finder._return_note(s, 10000, 64) == ""


def _real(s, program):
    import dataclasses
    s.c = dataclasses.replace(s.c, program=program)
    deal_finder._finalize_cash(s)
    return s


def test_alternatives_name_their_date():
    leader = _scored("EDI", "BUSINESS", "united", "JFK", 115000, 2887, date="2026-10-05")
    alt = _scored("EDI", "BUSINESS", "alaska", "JFK", 45000, 1426, date="2026-10-19")
    line = deal_finder._alt_line(alt, leader)
    assert "Oct 19" in line and "70,000 fewer points" in line
    alt.c.date = leader.c.date
    assert "same day" in deal_finder._alt_line(alt, leader)


def test_stale_program_choice_is_switched_after_repricing(monkeypatch):
    """JFK-EDI: United was chosen during selection, re-pricing then lowered its fare,
    and Alaska -- 45,000 Bilt instead of ~110,000 Chase -- was worth more by publication."""
    import funding
    monkeypatch.setattr(funding, "active_bonus", lambda *a, **k: None)
    # United ties 1:1 between Chase and Bilt; the tie goes to the pool you hold points in.
    monkeypatch.setattr(funding, "_funded_cache", {})
    monkeypatch.setattr(funding.ledger, "load_balances", lambda: {"chase_ur": 110000})
    funding._cheapest_transfer.cache_clear()
    united = _real(_scored("EDI", "BUSINESS", "united", "JFK", 115000, 3100, date="2026-10-05"),
                   "United MileagePlus")
    alaska = _real(_scored("EDI", "BUSINESS", "alaska", "JFK", 45000, 1426, date="2026-10-19"),
                   "Alaska Atmos Rewards")
    united.trip = alaska.trip = _trip()
    (leader,) = deal_finder.group_leaders([united, alaska])
    assert leader is united and leader.alt_awards == [alaska]
    # Fresh re-pricing lowers United's fare after the choice was made.
    united.one_way_cash = 2887.0
    deal_finder._finalize_cash(united)
    swaps = deal_finder.promote_better_alternatives([united], [united, alaska], None, None, set(), False)
    assert swaps == {id(united): alaska}
    assert alaska.alt_awards[0] is united and "United" in alaska.alternatives[0]
    # An alternative whose flights were never confirmed doesn't replace a checked leader.
    alaska.trip = None
    assert deal_finder.promote_better_alternatives([united], [united, alaska], None, None, set(), False) == {}
    funding._cheapest_transfer.cache_clear()


def test_a_close_connection_does_not_lead_over_a_nonstop(monkeypatch):
    """Sep 29: EWR-VIE led with a Krakow connection (Oct 23) over the still-bookable
    Austrian nonstop (Oct 11) on an $18 difference."""
    import funding
    monkeypatch.setattr(funding, "active_bonus", lambda *a, **k: None)
    funding._cheapest_transfer.cache_clear()
    via_krk = _real(_scored("VIE", "BUSINESS", "aeroplan", "EWR", 75000, 3485, date="2026-10-23"),
                    "Air Canada Aeroplan")
    nonstop = _real(_scored("VIE", "BUSINESS", "aeroplan", "EWR", 75000, 3467, date="2026-10-11"),
                    "Air Canada Aeroplan")
    via_krk.trip = _trip(nonstop=False, stops=1, connections=["KRK"])
    nonstop.trip = _trip(nonstop=True)
    assert via_krk.funded_surplus > nonstop.funded_surplus  # money alone picks Krakow
    (leader,) = deal_finder.group_leaders([via_krk, nonstop])
    assert leader is nonstop and "2026-10-23" in leader.other_dates
    # An unchecked date isn't discounted for stops it may not have, so it leads and
    # gets checked next; that is how the nonstop date gets looked at at all.
    nonstop.trip = None
    (leader,) = deal_finder.group_leaders([via_krk, nonstop])
    assert leader is nonstop
    # A connection that is clearly worth more still leads.
    big = _real(_scored("VIE", "BUSINESS", "aeroplan", "EWR", 75000, 4500, date="2026-10-23"),
                "Air Canada Aeroplan")
    big.trip = _trip(nonstop=False, stops=1, connections=["KRK"])
    nonstop.trip = _trip(nonstop=True)
    (leader,) = deal_finder.group_leaders([big, nonstop])
    assert leader is big
    funding._cheapest_transfer.cache_clear()


def test_rank_value_unchanged_by_the_quality_factor_refactor():
    s = _scored("ATH", "BUSINESS", "united", "EWR", 88000, 3500)
    s.trip = _trip(mixed_cabin=True, airport_changes=["LGA"])
    assert s.rank_value == pytest.approx(s.surplus * 0.4 * 0.5)
    s.trip = None
    assert s.rank_value == pytest.approx(s.surplus * deal_finder.UNVERIFIED_PENALTY)


def test_unchecked_multi_flight_award_counts_as_a_connection():
    """seats.aero direct=False means more than one flight number, so it can't be a
    nonstop: no reason to check it hoping it is one."""
    s = _scored("JNB", "BUSINESS", "united", "EWR", 88000, 3500)
    assert s.trip is None and not s.connecting  # direct=True: might be a nonstop
    s.c.direct = False
    assert s.connecting
    s.trip = _trip(nonstop=True)  # confirmed flight details win over the flag
    assert not s.connecting


def test_selection_that_runs_out_of_rounds_is_still_verified(monkeypatch):
    """Sep 30: selection churned for 12 rounds and four deals were emailed without a
    live check. Whatever is about to be published gets checked anyway."""
    checked = []

    def _fetch(aid, cabin, points):
        checked.append(aid)
        return award_trips.TripInfo(
            flights=["XX1"], connections=["ABC"], duration_min=600, departs_at="", arrives_at="",
            leg_cabins=[cabin.lower()], mixed_cabin=False, lower_cabin_legs=[], carriers="XX",
            booking_url=None, booking_label=None, other_itineraries=0, airport_changes=[],
            stops=1, nonstop=False, seats=2, current_points=points, price_matches=True)

    monkeypatch.setattr(deal_finder.award_trips, "fetch", _fetch)
    scored = [_scored(d, "BUSINESS", "aeroplan", "JFK", 60000, 3000)
              for d in ["ZRH", "FRA", "CAI", "LIS"]]
    for s in scored:
        s.c.id = f"{s.c.dest}:id"
    published = deal_finder.verify_selection(scored, lambda ls: ls[:2], rt_cache=None, trip_cache={},
                                             sources_reporting_seats=set(), round_trip=False,
                                             max_rounds=0)
    assert published and all(s.trip is not None for s in published)


def test_a_route_checked_as_connecting_stops_being_explored():
    """Oct 1: EWR-JNB's ~60 dates are all flagged direct (two flight numbers, two
    stops on Ethiopian), so each was checked in turn as a possible nonstop."""
    a = _scored("JNB", "BUSINESS", "united", "EWR", 88000, 3500, date="2027-04-11")
    b = _scored("JNB", "BUSINESS", "united", "EWR", 88000, 3500, date="2027-04-13")
    assert a.c.direct and not b.connecting  # nothing known yet: might be a nonstop
    a.c.id = "jnb-a"
    import unittest.mock as m
    with m.patch.object(deal_finder.award_trips, "fetch",
                        lambda *x: _trip(nonstop=False, stops=2, connections=["LFW", "ADD"])):
        deal_finder.attach_trips([a], {})
    assert b.connecting  # same route, checked as a connection
    # A different cabin or program on the same airports is a different schedule.
    assert not _scored("JNB", "PREMIUM_ECONOMY", "united", "EWR", 55000, 1600).connecting
    # One nonstop seen on the route is enough to keep exploring its dates.
    deal_finder.ROUTE_NONSTOP_SEEN[a.route_key] = True
    assert not b.connecting


def test_exploration_within_a_card_is_capped():
    """Checking only ever reveals flaws, so each check made the next unchecked option
    look better and get checked too (Oct 2: 133 lookups, didn't settle)."""
    leader = _scored("SIN", "BUSINESS", "aeroplan", "EWR", 102500, 3108)
    other = _scored("SIN", "BUSINESS", "united", "JFK", 110000, 3300)
    before = other.choice_value
    deal_finder.CARD_CHECKS[other.group_key] = deal_finder.MAX_EXPLORE_PER_CARD - 1
    assert other.choice_value == before  # still exploring this card
    deal_finder.CARD_CHECKS[other.group_key] = deal_finder.MAX_EXPLORE_PER_CARD
    assert other.choice_value == pytest.approx(before * deal_finder.UNVERIFIED_PENALTY)
    leader.trip = _trip(nonstop=True)
    assert leader.choice_value > 0  # checked options are unaffected by the cap
    assert deal_finder.CARD_CHECKS.get(("XXX", "BUSINESS"), 0) == 0


def test_verification_with_connections_settles_within_the_lookup_budget(monkeypatch):
    """Every checked award turns out to be a slow connection, on cards with several
    unchecked options each: the shape that ran out of rounds on Oct 1 and 2."""
    lookups = []

    def _fetch(aid, cabin, points):
        lookups.append(aid)
        return award_trips.TripInfo(
            flights=["XX1", "XX2"], connections=["ABC"], duration_min=2400, departs_at="",
            arrives_at="", leg_cabins=[cabin.lower()] * 2, mixed_cabin=False, lower_cabin_legs=[],
            carriers="XX", booking_url=None, booking_label=None, other_itineraries=0,
            airport_changes=[], stops=1, nonstop=False, seats=2, current_points=points,
            price_matches=True)

    monkeypatch.setattr(deal_finder.award_trips, "fetch", _fetch)
    scored = []
    for d in ["ZRH", "FRA", "CAI", "LIS"]:
        for i, (src, origin) in enumerate([("aeroplan", "JFK"), ("aeroplan", "EWR"),
                                           ("united", "JFK"), ("united", "EWR"),
                                           ("alaska", "JFK"), ("alaska", "EWR")]):
            s = _scored(d, "BUSINESS", src, origin, 60000, 3000 - 10 * i)
            s.c.id = f"{d}:{src}:{origin}"
            scored.append(s)
    msgs = []
    published = deal_finder.verify_selection(scored, lambda ls: ls[:4], rt_cache=None, trip_cache={},
                                             sources_reporting_seats=set(), round_trip=False,
                                             log=msgs.append)
    assert len(published) == 4 and all(s.trip is not None for s in published)
    assert not any("didn't settle" in m for m in msgs), msgs
    # Uncapped, every one of the 6 options per card was checked (24 lookups, 7 rounds)
    # and the same 4 awards were published anyway.
    assert len(lookups) <= 12, len(lookups)


def test_same_route_on_another_date_is_not_emailed_again():
    """Sep 27 - Oct 4: 74 of 152 emailed cards repeated a route/program/cabin already
    emailed; JFK-ANU on American went out on 5 different days."""
    prev = {"at": "2026-10-01T00:00:00", "cpp": 2.26, "points": 9500}
    d = {"source": "american", "origin": "JFK", "dest": "ANU", "cabin": "ECONOMY",
         "cpp": 2.24, "points": 9500, "date": "2026-10-28"}
    assert deal_finder.route_report_key(d) == "american|JFK|ANU|ECONOMY"
    assert not deal_finder.materially_better(d, prev)
    assert deal_finder.materially_better({**d, "cpp": 2.26 * 1.15}, prev)  # clearly better value
    assert deal_finder.materially_better({**d, "points": 8500}, prev)  # clearly fewer points


def test_long_itineraries_are_not_emailed():
    """Oct 6-18: 27 of 63 emailed cards were flagged slow, e.g. EWR-PVG Aeroplan via
    Delhi, 44.8 h door to door. The user: no savings are worth a 15-hour layover."""
    d = {"cpp": 3.55, "great_floor": 2.62, "slow": True}
    assert not deal_finder.worth_emailing(d)
    assert deal_finder.worth_emailing({**d, "slow": False})
    assert not deal_finder.worth_emailing({**d, "slow": False, "cpp": 2.80})  # under 1.10x the bar
    assert not deal_finder.worth_emailing({"cpp": 3.0, "great_floor": 1.0, "watch_bar": 2.9, "slow": False})


def test_route_history_is_seeded_from_per_award_keys():
    seeded = deal_finder.seed_reported_routes({
        "held:american|JFK|ANU|ECONOMY|9500|2026-10-25": "2026-10-01T10:00:00",
        "american|JFK|ANU|ECONOMY|10500|2026-10-14": "2026-09-28T10:00:00",
        "watch:Peru (dry season)|alaska|JFK|LIM|BUSINESS|50000|2027-06-27": "2026-10-02T10:00:00",
        "garbage": "2026-10-02T10:00:00"})
    assert seeded["american|JFK|ANU|ECONOMY"] == {
        "at": "2026-10-01T10:00:00", "cpp": float("inf"), "points": 9500}
    assert seeded["alaska|JFK|LIM|BUSINESS"]["points"] == 50000
    d = {"source": "alaska", "origin": "JFK", "dest": "LIM", "cabin": "BUSINESS", "cpp": 9.9,
         "points": 50000}
    assert not deal_finder.materially_better(d, seeded["alaska|JFK|LIM|BUSINESS"])
    assert deal_finder.materially_better({**d, "points": 45000}, seeded["alaska|JFK|LIM|BUSINESS"])


def _with_typical(s, typical, obs=5):
    s.est = fare_model.Estimate(typical, 0.16, obs, "route")
    return s


def test_fare_spike_ranks_lower_but_keeps_its_real_cpp():
    """Oct 4: EWR-ATH led at 5.77c on a $3,840 fare that is usually $2,260, 4 days out."""
    spike = _with_typical(_scored("ATH", "BUSINESS", "emirates", "EWR", 59000, 3840), 2260)
    assert spike.fare_spike == pytest.approx(3840 / 2260)
    assert spike.rank_cash == pytest.approx(2260 * deal_finder.FARE_SPIKE_CAP)
    assert spike.cpp == pytest.approx((3840 - 50) / 59000 * 100)  # the card's CPP is the real one
    assert spike.rank_surplus < spike.surplus
    assert any("usually costs" in n for n in spike.rank_notes)
    normal = _with_typical(_scored("ATH", "BUSINESS", "emirates", "EWR", 59000, 2600), 2260)
    assert normal.fare_spike is None and normal.rank_cash == 2600  # within the cap: untouched


def test_deal_good_only_on_a_pricey_day_is_not_emailed():
    """Oct 13: EWR-LIM business, 60.5k points on a $1,518 fare that is usually $861, was
    emailed at 2.43c. At the usual fare it is 1.34c, under the bar: a flexible traveler
    would pay cash on another date. Replay Oct 6-19: the rule caught 3 of the 3 emailed
    cards that later fell below the bar on a fare move away from a spike."""
    lim = _with_typical(_scored("LIM", "BUSINESS", "united", "EWR", 60500, 1518), 861)
    assert lim.cpp_at_typical == pytest.approx((861 - 50) / 60500 * 100)
    d = lim.to_dict()
    assert d["cpp"] >= 2.0 * 1.10  # clears today's bar with the email margin...
    assert d["cpp_at_typical"] == pytest.approx(1.34, abs=0.01)
    assert not deal_finder.worth_emailing(d)  # ...but not at the usual fare

    # Fare below its usual level (EWR-HKG, Oct 11): today's fare is what counts.
    hkg = _with_typical(_scored("HKG", "BUSINESS", "aeroplan", "EWR", 102500, 2930), 3133)
    assert hkg.cpp_at_typical == pytest.approx(hkg.cpp)
    assert deal_finder.worth_emailing(hkg.to_dict())

    # Only 2 real fares on the route: the usual fare isn't trusted, judged on today's.
    thin = _with_typical(_scored("LIM", "BUSINESS", "united", "EWR", 60500, 1518), 861, obs=2)
    assert thin.cpp_at_typical is None
    assert deal_finder.worth_emailing(thin.to_dict())


def test_no_cap_without_real_fares_on_the_route():
    """The model's distance-based guess (or 1-2 fares) can be off 30%+: no cap then."""
    guess = _scored("ATH", "BUSINESS", "emirates", "EWR", 59000, 3840)  # basis "model"
    assert guess.typical_fare is None and guess.rank_cash == 3840 and guess.fare_spike is None
    thin = _with_typical(_scored("KEF", "PREMIUM_ECONOMY", "flyingblue", "JFK", 28430, 1479), 569, obs=2)
    assert thin.rank_cash == 1479


def test_spiking_date_does_not_lead_the_card():
    """Same award on two dates: the one riding a fare spike no longer leads on it."""
    spike = _with_typical(_scored("VIE", "BUSINESS", "united", "EWR", 88000, 4488, date="2026-10-11"), 2763)
    # A date at a normal-but-high fare, just above the spike's cap (1.25 x $2,763 = $3,454).
    usual = _with_typical(_scored("VIE", "BUSINESS", "united", "EWR", 88000, 3460, date="2026-11-23"), 2763)
    assert spike.surplus > usual.surplus  # on real fares the spike wins by $1,028...
    (leader,) = deal_finder.group_leaders([spike, usual])
    assert leader is usual and "2026-10-11" in leader.other_dates  # ...capped, it no longer can
    # The cap limits the spike, it doesn't penalise it: a cheaper date still loses to it.
    cheap = _with_typical(_scored("VIE", "BUSINESS", "united", "EWR", 88000, 3000, date="2026-12-02"), 2763)
    (leader,) = deal_finder.group_leaders([spike, cheap])
    assert leader is spike


def test_google_lookups_are_logged_per_minute(monkeypatch):
    monkeypatch.setattr(deal_finder.flight_search, "lookup_log", lambda: [
        ("15:01", "one-way", True), ("15:02", "one-way", False), ("15:02", "round-trip", True),
        ("15:02", "one-way", True)])
    monkeypatch.setattr(deal_finder.flight_search, "backoff_stats", lambda: {"pauses": 1, "waited_s": 3.0})
    lines = []
    deal_finder._log_google_lookups(lines.append)
    assert lines == ["Google lookups by minute (one-way, round-trip; priced/total): 15:01 1/1 0/0 · 15:02 1/2 1/1",
                     "Paused 1 time(s) after empty Google answers, 3 s in all"]


def test_throttle_note_on_the_real_throttled_days_only():
    """Round trips priced: Oct 11 404/600, Oct 13 429/520, Oct 14 256/571. One-way
    lookups empty: Oct 11 37/246, Oct 13 25/261, Oct 14 130/234."""
    oct14 = {"one_way": 234, "one_way_empty": 130, "round_trips": 571, "round_trips_priced": 256}
    oct13 = {"one_way": 261, "one_way_empty": 25, "round_trips": 520, "round_trips_priced": 429}
    oct11 = {"one_way": 246, "one_way_empty": 37, "round_trips": 600, "round_trips_priced": 404}
    note = deal_finder.throttle_note(oct14)
    assert note and "130 of 234" in note and "315 of 571" in note
    assert deal_finder.throttle_note(oct13) is None
    assert "196 of 600" in deal_finder.throttle_note(oct11)  # round trips alone are enough
    assert deal_finder.throttle_note({}) is None  # digests from before this was recorded


def test_audit_flags_a_throttled_digest_and_reads_old_ones():
    import tools.audit_digest as audit
    throttled = {"google_coverage": {"one_way": 234, "one_way_empty": 130,
                                     "round_trips": 571, "round_trips_priced": 256}}
    assert audit.google_line(throttled).endswith("THROTTLED")
    assert "256/571 (45%)" in audit.google_line(throttled)
    old_normal = {"pricing": {"live": 150, "watch_live": 80, "explore_live": 4, "no_fare": 25}}
    line = audit.google_line(old_normal)
    assert "209/234" in line and "not recorded" in line and "THROTTLED" not in line


def test_google_probe_tells_a_block_from_an_empty_page():
    import tools.google_probe as probe
    assert probe.classify(429, "", "ECONOMY") == "http 429"
    assert probe.classify(200, "<p>Our systems have detected unusual traffic</p>", "ECONOMY") == "block page"
    assert probe.classify(200, "<html><body>nothing</body></html>", "ECONOMY") == "no payload"


def test_one_way_lookups_that_came_back_empty_are_asked_again(monkeypatch):
    """Oct 17: 119 of 254 one-way lookups came back empty and were never asked again,
    so those awards could never become deals. Re-asking the same empties on a runner
    priced 27 of 30 (Google probe, Oct 17 11:44 UTC)."""
    asked = []

    def _quote(o, d, dt, cab, **k):
        asked.append((d, k.get("refresh", False)))
        first_time = sum(1 for x in asked if x[0] == d) == 1
        price = None if (d == "CMN" and first_time) else 3000.0
        return cash_quotes.Quote(o, d, cab, dt, price, None, "t",
                                 deal_finder.datetime.now(deal_finder.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))

    monkeypatch.setattr(cash_quotes, "get_quote", _quote)
    monkeypatch.setattr(cash_quotes, "load", lambda: [])
    monkeypatch.setattr(deal_finder, "ONE_WAY_RETRY_PAUSE_S", 0)
    # Two awards on the same flight date (two programs), and one that priced first time.
    cmn_a = _scored("CMN", "BUSINESS", "united", "EWR", 88000, 1.0)
    cmn_b = _scored("CMN", "BUSINESS", "aeroplan", "EWR", 75000, 1.0)
    lis = _scored("LIS", "BUSINESS", "flyingblue", "JFK", 60000, 1.0)
    for s in (cmn_a, cmn_b, lis):
        s.cash = s.cpp = s.surplus = None
        s.p_great = 0.9
    stats = deal_finder.price_promising([cmn_a, cmn_b, lis], max_lookups=5, log=lambda m: None)
    assert cmn_a.cash == 3000.0 and cmn_b.cash == 3000.0
    assert asked.count(("CMN", False)) == 1 and asked.count(("CMN", True)) == 1  # one retry per flight
    assert stats["no_fare"] == 1 and stats["retried"] == 1 and stats["recovered"] == 1


def test_one_way_retries_stop_at_their_limit(monkeypatch):
    calls = []
    monkeypatch.setattr(cash_quotes, "get_quote", lambda o, d, dt, cab, **k: calls.append(k.get("refresh"))
                        or cash_quotes.Quote(o, d, cab, dt, None, None, "t", "2026-10-17T12:00:00Z"))
    monkeypatch.setattr(cash_quotes, "load", lambda: [])
    monkeypatch.setattr(deal_finder, "ONE_WAY_RETRY_PAUSE_S", 0)
    monkeypatch.setattr(deal_finder, "ONE_WAY_RETRY_MAX", 2)
    scored = [_scored(d, "BUSINESS", "united", "EWR", 88000, 1.0) for d in ("CMN", "LIS", "NRT", "ICN")]
    for s in scored:
        s.cash = s.cpp = s.surplus = None
        s.p_great = 0.9
    stats = deal_finder.price_promising(scored, max_lookups=10, log=lambda m: None)
    assert calls.count(True) == 2 and stats["retried"] == 2 and stats["recovered"] == 0


def test_audit_flags_a_card_priced_on_an_earlier_days_fare():
    """Oct 18 emailed JFK-PUJ at $229, a quote saved on Oct 16; Google said $154 that day.
    The audit now names any published card whose exact-date fare predates the run."""
    import tools.audit_digest as audit
    card = {"origin": "JFK", "dest": "PUJ", "cabin": "ECONOMY", "date": "2026-11-09"}

    def quote(fetched_at, price=229.0):
        return {"origin": "JFK", "dest": "PUJ", "cabin": "ECONOMY", "date": "2026-11-09",
                "price_usd": price, "fetched_at": fetched_at}
    run = "2026-10-18T12:37:00Z"
    assert audit.old_fare(card, [quote("2026-10-16T13:02:11Z")], run) == "2026-10-16"
    assert audit.old_fare(card, [quote("2026-10-18T12:49:30Z")], run) is None  # this run
    assert audit.old_fare(card, [quote("2026-10-18T08:00:00Z")], run) is None  # within 6 h
    assert audit.old_fare(card, [quote("2026-10-16T13:02:11Z", price=None)], run) is None  # no fare
    assert audit.old_fare(card, [], run) is None
    first = {**card, "cabin": "FIRST"}  # first is priced against business fares
    assert audit.old_fare(first, [{**quote("2026-10-10T00:00:00Z"), "cabin": "BUSINESS"}], run) == "2026-10-10"


def _card(dest, cpp, bar=2.0, **kw):
    return {"source": "aeroplan", "origin": "JFK", "dest": dest, "cabin": "BUSINESS",
            "cpp": cpp, "great_floor": bar, "new": False, "slow": False, "cpp_at_typical": None,
            "fare_this_run": True, **kw}


def test_still_available_picks_only_exceptional_repeats_best_first_capped_at_three():
    from datetime import datetime, timezone
    now = datetime(2026, 10, 23, 13, 0, tzinfo=timezone.utc)
    week_ago = "2026-10-15T13:00:00+00:00"
    cards = [_card("A", 3.2), _card("B", 4.0), _card("C", 3.6), _card("D", 3.4),
             _card("E", 2.9),                         # 1.45x: good, not exceptional
             _card("F", 5.0, slow=True),              # long itinerary: never emailed
             _card("G", 5.0, cpp_at_typical=1.9),     # under the bar at the usual fare
             _card("H", 5.0),                         # never emailed before
             _card("I", 5.0, new=True)]               # new today: goes in the normal sections
    routes = {f"aeroplan|JFK|{c}|BUSINESS": {"at": week_ago, "cpp": 3.0, "points": 1}
              for c in "ABCDEFGI"}
    picked = deal_finder.pick_still_available([(c["dest"], c) for c in cards], routes, {}, now)
    assert [d["dest"] for d in picked] == ["B", "C", "D"]


def test_still_available_lists_an_award_once_when_it_is_in_two_sections():
    from datetime import datetime, timezone
    now = datetime(2026, 10, 23, tzinfo=timezone.utc)
    routes = {"aeroplan|JFK|A|BUSINESS": {"at": "2026-10-10T00:00:00+00:00", "cpp": 3, "points": 1}}
    top, watch = _card("A", 4.0), _card("A", 4.0, watch_bar=2.0)
    picked = deal_finder.pick_still_available([("A", top), ("watch:x|A", watch)], routes, {}, now)
    assert len(picked) == 1


def test_an_empty_fresh_answer_is_asked_again_before_the_old_fare_is_kept(monkeypatch):
    """Nov 13-14 (Google throttled): 8 of 29 and 10 of 28 published cards kept an
    earlier day's fare because their one fresh lookup came back empty, and 4 of 12
    emailed cards Nov 8-14 went out that way (JFK-EZE on a 13-day-old fare). The
    end-of-run one-way retry recovers ~80% of empties; the fresh check had none."""
    monkeypatch.setattr(deal_finder, "FRESH_RETRY_PAUSE_S", 0)
    s, asked = _puj_store(monkeypatch, [None, 154.0])
    stats = deal_finder.reprice_fresh([s], log=lambda m: None)
    assert asked == [("JFK", "PUJ", "2026-11-09")] * 2
    assert s.cash == 154.0
    assert stats["repriced"] == 1 and stats["failed"] == 0 and stats["retried"] == 1


def test_a_round_note_says_what_a_check_changed_on_a_deal_that_fell_below_bar():
    """Nov 16: JetBlue KEF economy fell below bar on 12 checked dates in a row and
    the round notes only said "below bar", so the cause couldn't be read off the log."""
    s = _scored("KEF", "ECONOMY", "jetblue", "JFK", 12700, 380)
    valued = {id(s): (2.15, 380.0)}
    s.trip = _trip(stops=1, nonstop=False)
    deal_finder._set_cash(s, 300.0)  # (300 - 50 taxes) / 12,700 = 1.97c
    note = deal_finder._round_note(3, [s], [], {id(s)}, lambda _s: 2.08, valued)
    assert "below bar (2.15→1.97¢ vs 2.08, $380→$300, 1 stop(s))" in note


def test_thin_margins_are_not_emailed():
    """Dec 18 live re-price of the 19 new emailed cards Nov 16-Dec 16: of the 5 emailed
    under 1.20x their bar, 3 fell below it within 6-11 days (EWR-KEF, EWR-PUJ, JFK-AKL
    Flying Blue PE); of the 14 at 1.20x+, only JFK-BCN, which cleared the bar at the
    route's usual fare by 0.6%. User's call: 1.20x today and 1.10x at the usual fare."""
    kef = {"cpp": 2.40, "great_floor": 2.08, "cpp_at_typical": 2.383}  # 1.154x: fell to 1.73c
    assert not deal_finder.worth_emailing(kef)
    bcn = {"cpp": 3.564, "great_floor": 2.7125, "cpp_at_typical": 2.73}  # 1.31x, 1.006x usual
    assert not deal_finder.worth_emailing(bcn)
    # Held up: EWR-DEL PE Dec 13 (1.264x, no usual fare), JFK-CMN Flying Blue J Dec 16
    # (2.03x, 1.196x at the usual fare).
    assert deal_finder.worth_emailing({"cpp": 2.275, "great_floor": 1.80, "cpp_at_typical": None})
    assert deal_finder.worth_emailing({"cpp": 4.62, "great_floor": 2.27, "cpp_at_typical": 2.715})
