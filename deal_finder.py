"""
Deal finder: separates the wheat from the chaff in seats.aero award space.

Pipeline (one run, ~20 minutes, ~300-400 seats.aero calls of 1,000/day: ~240 for
the scan, the rest for flight details and the return-leg scan):
  1. SCAN      award_scanner: every fresh award on scan_config.json's routes (plus
               watchlist destinations), in programs your active pools can transfer to.
  2. ESTIMATE  fare_model: estimated cash fare + uncertainty for every candidate,
               giving est. CPP and P(clears the bar). Watchlist matches use their
               own bar and get pricing priority.
  3. PRICE     cash_quotes (free Google Flights): real one-way fares for the most
               promising candidates. A saved quote also covers nearby dates: within
               2 / 7 / 14 days, up to 3 / 7 / 14 days old, for trips up to 45 / 120 /
               more days out.
  4. MATCH     cash_quotes.comparable_fare: nonstop award -> cheapest fare with at
               most 1 stop; otherwise cheapest fare. First class vs business fare.
  5. ROUND TRIP  for deals that make the report, also price a 7-night round trip;
               the award is valued against the LOWER of the one-way fare and half
               the round trip (one-way fares are often far above half a round trip).
  6. RANK      one card per destination + cabin, led by the option worth most in the
               points you'd actually spend (choice_value); other dates, origins and
               programs are listed under it. Cards rank by rank_value: dollars above
               what the points are usually worth, on today's fare capped at 1.25x the
               route's usual fare, discounted for flaws (mixed cabin, slow, stale,
               unverified...). Economy/premium economy and business/first are chosen
               separately, at most MAX_PER_PROGRAM (6) cards per program.
  7. REPORT    deal_digest.json (the site's Top Deals page) + email of trips not
               emailed in the last ROUTE_MEMORY_DAYS (or materially better since):
               held miles, then watchlist hits, then the top list, then a few
               "Still available" repeats.

Usage:
    python deal_finder.py                 # scan, price, save digest, email new deals
    python deal_finder.py --no-email
    python deal_finder.py --include-planned   # preview cards you don't hold yet
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import date as date_cls
from datetime import datetime, timedelta, timezone

import award_history
import award_scanner
import award_taxes
import award_trips
import cash_quotes
import deal_email
import fare_model
import seats_aero
import flight_search
import funding
import ledger
import valuation

_BASE = os.path.dirname(os.path.abspath(__file__))
DIGEST_PATH = os.path.join(_BASE, "deal_digest.json")

MIN_P_GREAT_TO_PRICE = 0.2
MIN_P_WATCH_TO_PRICE = 0.05
WATCH_PRIORITY_BOOST = 5.0
DEFAULT_MAX_LOOKUPS = 150
DEFAULT_MAX_WATCH_LOOKUPS = 80  # separate per-run lookup limit so a long watchlist can't starve the general scan
DEFAULT_TOP = 20
REPORT_COOLDOWN_DAYS = 14
# How long a route/program/cabin emailed once is remembered: within it, the trip is
# emailed as new again only if materially better. Oct 26-Nov 7, with 14 days, 18 of 37
# emailed cards re-sent a trip emailed 14-26 days earlier at no better value; departures
# are 30+ days out, so the same awards stay listed for weeks.
ROUTE_MEMORY_DAYS = 60
ROUND_TRIP_STAY_DAYS = 7
ROUND_TRIP_FALLBACK_STAYS = (7, 4, 2)  # shorter stays when the 7-night return is past the booking window
# When no round trip can be priced, value the award at this share of the one-way
# fare instead of the full one-way fare. Measured on 210 published deals whose round
# trip WAS priced (digest history, Sep 2026): half a round trip ran a median 0.81x
# the one-way fare (economy 0.84, business 0.79) and was the cheaper of the two 78% of
# the time. Using the raw one-way fare let a lookup outage (Sep 27: Google answered 8
# of 48 round-trip checks) publish deals at ~1.25x their value, six below their bar.
RT_HALF_ESTIMATE_RATIO = 0.81
# The estimate already removes the typical overstatement; this only discounts for
# the uncertainty that remains (the ratio's interquartile range is 0.67-0.92).
NO_ROUND_TRIP_PENALTY = 0.85
RT_RETRY_MAX = 60  # round-trip lookups re-tried at the end of the run, after the ones that failed
RT_RETRY_PAUSE_S = 2.0  # spacing between retries: failures come in bursts when Google throttles
# One-way lookups that came back empty are asked once more at the end of pricing.
# Google's empties are often false (Oct 17 probe: 27 of 30 of a run's empties priced
# when re-asked from a runner), and an award with no fare can never become a deal.
ONE_WAY_RETRY_MAX = 60
ONE_WAY_RETRY_PAUSE_S = 2.0
RT_OUTAGE_SHARE = 0.3  # above this share of reported deals on an estimate, the email says so
# A run counts as throttled by Google past either line. Round trips priced, Oct 2026:
# 82-83% on normal days (Oct 12-13), 67% Oct 10-11, 57% Oct 4, 45% Oct 14. One-way
# lookups empty: 1-15% normal (Oct 4-13), 40% Oct 10, 56% Oct 14.
THROTTLE_ONE_WAY_EMPTY = 0.3
THROTTLE_RT_PRICED_MIN = 0.7
UNVERIFIED_PENALTY = 0.6  # never re-checked live: stops, seats and current price unknown
# Within one card, a confirmed connection must be worth this much more than a nonstop
# to lead it. Chosen so a small fare wobble can't flip a nonstop to a connection;
# long detours are discounted separately (slow) on top of this.
CONNECTION_MARGIN = 0.15
# Ranking ignores the part of a fare spike beyond this multiple of the route's typical
# fare (see `rank_cash`). Short-notice fares run a median 1.29x typical and 38% of
# cards within 14 days of departure were over 1.4x (Sep 27 - Oct 5), so a great CPP
# there often means an expensive fare, not a cheap award.
FARE_SPIKE_CAP = 1.25
# ...but only where the fare model has this many real fares on the route+cabin. Its
# estimate for an unseen route (or thin premium economy data) can be off by 30%+.
MIN_ROUTE_FARES_FOR_CAP = 3
# Per run: route_key -> whether any checked award on that route was a nonstop.
# Filled as flight details arrive; reset at the start of run().
ROUTE_NONSTOP_SEEN: dict[tuple, bool] = {}
# Per run: group_key -> awards checked on seats.aero for that card. Past
# MAX_EXPLORE_PER_CARD, unchecked options carry the unverified discount when
# choosing the leader, so checking stops cascading through every program and
# origin for the destination (Oct 2: 133 lookups, didn't settle in 12 rounds).
CARD_CHECKS: dict[tuple, int] = {}
MAX_EXPLORE_PER_CARD = 2
# Measured on the real quote store: the haircut from pooling dates is nearly flat
# from a 2-day window (6.8% mean) to 21 days (8.8%), so this is day-to-day fare
# volatility, not seasonality. It only climbs past ~21 days (30 days: 10.5%), and
# 14 pools 93% as many awards as 21 with a lower median distortion.
RECONCILE_WINDOW_DAYS = 14
RECONCILE_OUTLIER_FLOOR = 0.4  # a lone quote below this share of the cluster median is suspect
SLOW_MIN_EXTRA_MIN = 300  # a short hop may add this much for a connection before it's "slow"
SLOW_MAX_EXTRA_MIN = 360  # ...and no itinerary may add more than this, however long the flight
UNKNOWN_TAXES_PENALTY = 0.85  # taxes reported as $0 and nothing to estimate from
ESTIMATED_TAXES_PENALTY = 0.95  # taxes estimated from similar awards, not this one's
MAX_TRIP_LOOKUPS = 260  # seats.aero calls for live re-verification, on top of the ~240-call scan
INTERACTIVE_TRIP_LOOKUPS = 40  # a button press shares the same 1,000/day as the scheduled run
ROUND_TRIP_CHECK_EXTRA = 15  # also round-trip-check this many runners-up, since leaders can drop out
WATCH_DEALS_PER_ENTRY = 2
HOLDOUT_LOOKUPS = 5  # deliberate duplicates near an existing quote, to measure reuse error
EXPLORE_SHARE = 0.25  # of the per-run Google lookup limit, spent on route+cabin cells we haven't priced lately
EXPLORE_STALE_DAYS = 10
# How much a route's own price history may move a deal up or down the list.
HISTORY_WEIGHT = 0.3
FRESH_PRICE_SHORTLIST = True  # re-price reported deals on their own date before publishing
ESTIMATE_DRIFT_WARN_PCT = 45  # fare model is ~28% median error on unseen routes; well past that is a problem
MAX_PER_PROGRAM = 6  # one program's routine pricing shouldn't fill the whole list
WATCH_EMAIL_MAX = 10  # most valuable new watchlist hits per email; the rest are on Top Deals
HELD_MILES_DEALS = 5  # "book now with miles you already have" section size


def price_cabin(cabin: str) -> str:
    """Cabin to compare cash fares against. Google's "first" search returns
    business or mixed-cabin itineraries on the many routes with no true first
    cabin, which would inflate CPP; first-class awards are valued against the
    business fare instead (conservative)."""
    return "BUSINESS" if cabin == "FIRST" else cabin


# ── watchlist ────────────────────────────────────────────────────────────────
@dataclass
class WatchEntry:
    label: str
    dests: list[str]
    origins: list[str] | None = None
    cabins: list[str] | None = None
    start: str | None = None
    end: str | None = None
    bar: float | None = None  # CPP bar; None = that program's usual standout bar

    @classmethod
    def from_config(cls, raw: dict) -> "WatchEntry":
        def up(xs):
            return [x.strip().upper() for x in xs] if xs else None
        return cls(label=raw.get("label") or ", ".join(raw["dests"]), dests=up(raw["dests"]),
                   origins=up(raw.get("origins")), cabins=up(raw.get("cabins")),
                   start=raw.get("start"), end=raw.get("end"),
                   bar=float(raw["bar"]) if raw.get("bar") is not None else None)

    def matches(self, c: award_scanner.AwardCandidate) -> bool:
        return (c.dest in self.dests
                and (not self.origins or c.origin in self.origins)
                and (not self.cabins or c.cabin in self.cabins)
                and (not self.start or c.date >= self.start)
                and (not self.end or c.date <= self.end))

    def bar_for(self, cabin: str, program: str = "") -> float:
        return self.bar if self.bar is not None else valuation.great_floor(cabin, program)


def load_watchlist(config: dict) -> list[WatchEntry]:
    return [WatchEntry.from_config(w) for w in config.get("watchlist", []) if w.get("dests")]


# ── scoring ──────────────────────────────────────────────────────────────────
@dataclass(eq=False, slots=True)  # one per scanned award: slots matter at ~150k
class Scored:
    c: award_scanner.AwardCandidate
    taxes_usd: float
    est: fare_model.Estimate
    floor: float
    est_cpp: float
    p_great: float
    watch: list[WatchEntry] = field(default_factory=list)
    p_watch: float = 0.0
    cash: float | None = None
    cash_approx: bool = False
    cash_basis: str = ""
    quote_basis: str = ""  # how the one-way fare was chosen, before round-trip comparison
    taxes_basis: str = ""  # set when the taxes are an estimate, saying where it came from
    same_carrier_cash: float | None = None
    same_carrier_code: str | None = None  # which airline that reference fare is on
    one_way_cash: float | None = None
    round_trip_half: float | None = None
    cpp: float | None = None
    surplus: float | None = None
    other_dates: list[str] = field(default_factory=list)
    alternatives: list[str] = field(default_factory=list)
    alt_awards: list["Scored"] = field(default_factory=list)  # the awards behind `alternatives`
    held_miles: int = 0  # miles you already hold in this award's program
    trip: award_trips.TripInfo | None = None
    quote: cash_quotes.Quote | None = None
    rt_unavailable: bool = False  # couldn't price a round trip (lookup failed, or date too far out)
    rt_stay_nights: int = ROUND_TRIP_STAY_DAYS
    trip_unverified: bool = False  # the live re-check failed; not proof the award is gone
    trip_checked: bool = False  # a live re-check was attempted at all (failed or not)
    history_pct: float | None = None  # 1.0 = cheapest this route/cabin/month has been in 90 days
    history_days: int = 0
    return_option: dict | None = None  # a return award found in the same scan
    dropped: bool = False  # re-verification says it's gone, repriced, or sold out
    fare_reconciled: bool = False  # revalued at a cheaper fare found on a nearby date
    own_one_way: float | None = None  # this date's own comparable fare, before any pooling
    pooled_nonstop: bool = False  # which fare pool the pooled fare came from (<=1 stop or any)
    returns_checked: bool = False  # the way home was actually scanned for this deal

    @property
    def age_days(self) -> float | None:
        try:
            seen = datetime.fromisoformat(self.c.updated_at.replace("Z", "+00:00"))
        except (ValueError, AttributeError):
            return None
        return (datetime.now(timezone.utc) - seen).total_seconds() / 86400

    @property
    def age_shown(self) -> int | None:
        """Whole days since seats.aero last confirmed this award.

        One number for every surface: formatting the raw float in one place and a
        rounded copy in another printed "6 days" and "7 days" on the same card.
        """
        age = self.age_days
        return None if age is None else int(age)

    @property
    def unverified(self) -> bool:
        """Published without a live seats.aero re-check of the actual itinerary.

        Never attempted (the verification loop ran out of passes) or the lookup
        failed. Either way the stop count, seat count and current price are
        unknown, so the deal is flagged and ranked below checked ones rather
        than being presented as if it were confirmed.
        """
        return self.trip is None

    @property
    def taxes_estimated(self) -> bool:
        """seats.aero reported nothing and we substituted a typical figure."""
        return bool(self.taxes_basis) and self.taxes_usd > 0

    @property
    def taxes_unknown(self) -> bool:
        """No figure from seats.aero and nothing to estimate from either.

        Even a $0-surcharge award carries US departure tax, so a missing figure
        left at zero flatters CPP. Say so instead of showing a confident "$0".
        """
        return self.taxes_usd <= 0

    @property
    def nonstop(self) -> bool | None:
        """True/False once flight details are known; None before that.

        seats.aero's `direct` flag only means "one flight number" -- EWR-JNB is
        flagged direct but stops twice -- so it is never used to pick a fare.
        """
        return None if self.trip is None else self.trip.nonstop

    @property
    def slow(self) -> bool:
        """Itinerary takes far longer than flying the distance nonstop would.

        A pure ratio is blind on ultra-long-haul: 1.8x a 17-hour flight allows a
        30-hour trip, so EWR-HKG via Lome AND Addis Ababa (28h10m, eleven hours
        of detour) passed unflagged. The extra time is capped in hours as well as
        proportionally, with a floor so a short hop that adds one connection
        isn't flagged for it.

        Anchored to how the industry defines a reasonable routing: IATA's Maximum
        Permitted Mileage is 120% of the shortest operated distance, and award
        routings are typically allowed up to ~150% of it.
        """
        if not self.trip or not self.trip.duration_min or not self.c.distance:
            return False
        nonstop_min = self.c.distance / 500 * 60 + 45
        extra = self.trip.duration_min - nonstop_min
        return extra > max(SLOW_MIN_EXTRA_MIN, min(0.5 * nonstop_min, SLOW_MAX_EXTRA_MIN))

    @property
    def rank_notes(self) -> list[str]:
        """Why this deal was ranked below its dollar value, in plain words."""
        notes = []
        if self.trip and self.trip.mixed_cabin:
            notes.append("part of the trip is in a lower cabin")
        if self.trip and self.trip.airport_changes:
            notes.append("you'd change airports mid-trip")
        if self.slow:
            notes.append("much slower than flying direct")
        if (self.age_days or 0) > 5:
            notes.append(f"last confirmed {self.age_shown} days ago")
        if self.fare_spike:
            notes.append(f"today's fare is {self.fare_spike:.1f}x what this route usually costs "
                         f"(ranked as if it were ${self.rank_cash:,.0f})")
        if self.rt_unavailable:
            notes.append("no round-trip fare could be priced, so the fare is an estimate")
        if self.trip_unverified:
            notes.append("couldn't re-check it with seats.aero just now")
        elif self.unverified:
            notes.append("we couldn't confirm the flights, stops or seats on this one")
        if self.taxes_unknown:
            notes.append("seats.aero reported no taxes, so the real cost may be higher")
        elif self.taxes_estimated:
            notes.append(f"seats.aero reported no taxes, so this uses an estimated "
                         f"${self.taxes_usd:,.0f} ({self.taxes_basis})")
        return notes

    @property
    def typical_fare(self) -> float | None:
        """What this route and cabin usually costs one way, if the model knows it from
        real fares on the route rather than guessing from distance."""
        if self.est.basis != "route" or self.est.route_obs < MIN_ROUTE_FARES_FOR_CAP:
            return None
        return self.est.median_price

    @property
    def rank_cash(self) -> float | None:
        """The fare used for RANKING: today's fare, capped at FARE_SPIKE_CAP x typical.

        Design decision (Oct 5; README "Ranking"): CPP shown on the card and the bar a
        deal must clear always use the real fare -- the savings are real if you were
        going to fly that day. But ranking by them put fare spikes at the top: EWR-ATH
        led at 5.77c on a $3,840 fare that is usually $2,260, four days out. Capping
        sorts those lower without discarding them.
        """
        if self.cash is None:
            return None
        typical = self.typical_fare
        return self.cash if typical is None else min(self.cash, typical * FARE_SPIKE_CAP)

    @property
    def cpp_at_typical(self) -> float | None:
        """CPP at the lower of today's fare and the route's usual fare (None when the usual
        fare isn't known from real fares). The email requires the bar here too: a deal
        that only looks good because today's fare is high isn't one for a flexible
        traveler, who would pay cash on another date (user, Oct 19; docs/decisions.md)."""
        typical, cash = self.typical_fare, self.cash
        if typical is None or cash is None:
            return None
        return valuation.compute_cpp(min(cash, typical), self.taxes_usd, self.c.points)

    @property
    def fare_spike(self) -> float | None:
        """Today's fare as a multiple of typical, when ranking capped it."""
        typical, cash = self.typical_fare, self.cash
        if typical is None or cash is None or cash <= typical * FARE_SPIKE_CAP:
            return None
        return cash / typical

    @property
    def rank_surplus(self) -> float | None:
        """surplus (vs the program's usual value) on the capped fare."""
        if self.rank_cash is None:
            return None
        return (self.rank_cash - self.taxes_usd) - self.c.points * self.baseline / 100

    def rank_surplus_vs(self, bar: float) -> float | None:
        if self.rank_cash is None:
            return None
        return (self.rank_cash - self.taxes_usd) - self.c.points * bar / 100

    @property
    def quality_factor(self) -> float:
        """Discounts for what makes a deal worse than its CPP says, as far as it is known.

        Excludes `unverified`: that is "not checked yet", not a flaw of the trip.
        """
        f = 1.0
        if self.trip and self.trip.mixed_cabin:
            f *= 0.4
        if self.trip and self.trip.airport_changes:
            f *= 0.5  # self-transfer between airports mid-trip
        if self.slow:
            f *= 0.75
        if (self.age_days or 0) > 5:
            f *= 0.85
        if self.rt_unavailable:
            f *= NO_ROUND_TRIP_PENALTY
        if self.taxes_unknown:
            f *= UNKNOWN_TAXES_PENALTY  # CPP was computed as if the taxes were $0
        elif self.taxes_estimated:
            f *= ESTIMATED_TAXES_PENALTY  # a figure, but not this award's own
        return f

    @property
    def rank_value(self) -> float:
        """Dollar surplus on the capped fare, discounted for things that make a deal
        worse than its CPP says."""
        v = self.rank_surplus or 0.0
        if v <= 0:
            return v  # discounts on a negative surplus would rank a worse deal higher
        v *= self.quality_factor
        if self.history_pct is not None:
            # Nudge by how unusual this price is for this route, not just its size.
            v *= 1 + HISTORY_WEIGHT * (self.history_pct - 0.5) * 2
        if self.unverified:
            v *= UNVERIFIED_PENALTY
        return v

    @property
    def choice_value(self) -> float | None:
        """Which award leads a card (same destination and cabin): funded surplus after
        the quality discounts, and a confirmed connection must beat a nonstop by
        CONNECTION_MARGIN.

        Money alone let EWR-VIE lead with a Krakow connection over the Austrian
        nonstop two weeks earlier, still bookable, on an $18 difference. An award not
        yet checked carries no stop discount, so it leads, gets checked, and only
        then pays for its stops -- which is what gets a nonstop date looked at.
        """
        v = self.funded_surplus
        if v is None or v <= 0:
            return v
        v *= self.quality_factor
        if self.connecting:
            v /= 1 + CONNECTION_MARGIN
        if self.trip is None and CARD_CHECKS.get(self.group_key, 0) >= MAX_EXPLORE_PER_CARD:
            # Checking only ever reveals flaws (stops, detours), so an unchecked
            # option always looks a little better than a checked one. Without a
            # limit each check promotes the next unchecked option, and so on.
            v *= UNVERIFIED_PENALTY
        return v

    @property
    def connecting(self) -> bool:
        """Known to involve a connection.

        Confirmed from flight details when checked. Before that, seats.aero's
        `direct` flag can still rule a nonstop OUT: it means "one flight number", and
        a nonstop always is one, so direct=False is certainly a connection (direct=True
        proves nothing -- ET515 EWR-LFW-ADD is one number with a stop). Without this,
        every unchecked date on a route with no nonstop at all looked like a possible
        nonstop, led, was checked, and was demoted in turn: Sep 30 spent 155 lookups
        and ran out of rounds, publishing four deals unchecked.
        """
        if self.trip is not None:
            return not self.trip.nonstop
        if not self.c.direct:
            return True
        # direct=True proves little: Ethiopian's EWR-JNB (two flight numbers, two
        # stops) is flagged direct, so ~60 JNB/CPT dates each looked like a possible
        # nonstop and were checked in turn (Oct 1: 117 lookups, didn't settle in 12
        # rounds). Same program, airports and cabin fly the same schedule, so once
        # dates on a route have been checked and none was nonstop, assume the rest
        # aren't either.
        return ROUTE_NONSTOP_SEEN.get(self.route_key) is False

    @property
    def route_key(self) -> tuple:
        return (self.c.source, self.c.origin, self.c.dest, self.c.cabin)

    @property
    def bookable_now(self) -> bool:
        return self.held_miles >= self.c.points

    @property
    def group_key(self) -> tuple:
        # One entry per destination+cabin: other dates, origins and programs for the
        # same trip become "other dates" / "alternatives" rather than separate rows.
        return (self.c.dest, self.c.cabin)

    @property
    def report_key(self) -> str:
        return "|".join([self.c.source, self.c.origin, self.c.dest, self.c.cabin,
                         str(self.c.points), self.c.date])

    @property
    def baseline(self) -> float:
        """What these points are normally worth, in cents."""
        return valuation.baseline_cpp(self.c.program, self.c.cabin)

    def surplus_vs(self, bar: float) -> float | None:
        if self.cash is None:
            return None
        return (self.cash - self.taxes_usd) - self.c.points * bar / 100

    @property
    def funded_surplus(self) -> float | None:
        """Dollar surplus over what you'd actually spend: your held miles, then the
        card points needed (bonuses applied), valued on one yardstick per card.

        Chooses between programs for the same trip. surplus_vs() values each award at
        its own program's baseline, so a United award (miles "worth" 1.68c) beat an
        Aeroplan one (2.10c) needing 20,000 fewer Chase points for the same flight.
        """
        if self.cash is None:
            return None
        return (self.rank_cash - self.taxes_usd) - funding.opportunity_cost_usd(
            self.c.program, self.c.cabin, self.c.points, self.held_miles)

    def to_dict(self) -> dict:
        c = self.c
        return {
            "origin": c.origin, "dest": c.dest, "program": c.program, "source": c.source,
            "cabin": c.cabin, "date": c.date, "points": c.points,
            "taxes": round(c.taxes, 2), "currency": c.taxes_currency, "taxes_usd": round(self.taxes_usd, 2),
            "cash_price": self.cash, "cash_is_approx": self.cash_approx, "cash_cabin": price_cabin(c.cabin),
            "cash_basis": self.cash_basis, "same_carrier_cash": self.same_carrier_cash,
            "same_carrier_code": self.same_carrier_code,
            "one_way_cash": self.one_way_cash, "round_trip_half": self.round_trip_half,
            "cpp": round(self.cpp, 3) if self.cpp is not None else None,
            "great_floor": self.floor, "baseline_cpp": self.baseline, "surplus_usd": round(self.surplus, 0) if self.surplus is not None else None,
            "est_cash": round(self.est.median_price), "est_cpp": round(self.est_cpp, 2),
            "p_great": round(self.p_great, 2), "seats": c.seats, "direct": c.direct, "airlines": c.airlines,
            "other_dates": self.other_dates, "alternatives": self.alternatives, "updated_at": c.updated_at,
            "id": c.id, "age_days": round(self.age_days, 1) if self.age_days is not None else None,
            "age_shown": self.age_shown,
            "trip": self.trip.as_dict() if self.trip else None, "slow": self.slow,
            "rt_unavailable": self.rt_unavailable, "nonstop": self.nonstop,
            "trip_unverified": self.trip_unverified, "unverified": self.unverified,
            "taxes_unknown": self.taxes_unknown, "taxes_estimated": self.taxes_estimated,
            "taxes_basis": self.taxes_basis, "rank_notes": self.rank_notes,
            "history_pct": round(self.history_pct, 2) if self.history_pct is not None else None,
            "history_days": self.history_days, "return_option": self.return_option,
            "returns_checked": self.returns_checked,
            "ranked_value_usd": round(self.rank_value) if self.surplus is not None else None,
            "typical_fare": round(self.typical_fare) if self.typical_fare else None,
            "cpp_at_typical": (round(self.cpp_at_typical, 3)
                               if self.cpp_at_typical is not None else None),
            "rank_cash": round(self.rank_cash) if self.rank_cash is not None else None,
            # This date's own fare came from Google in this run (not a saved or
            # borrowed one): what "re-checked today" in the email needs.
            "fare_this_run": _fetched_this_run(self),
            "fare_spike": round(self.fare_spike, 2) if self.fare_spike else None,
            "held_miles": self.held_miles, "bookable_now": self.bookable_now,
            "top_up_needed": max(c.points - self.held_miles, 0) if self.held_miles else None,
        }


def score_candidates(cands: list[award_scanner.AwardCandidate], model: fare_model.FareModel,
                     watchlist: list[WatchEntry] | None = None,
                     program_balances: dict[str, int] | None = None) -> list[Scored]:
    est_cache: dict[tuple, fare_model.Estimate] = {}
    tax_table = award_taxes.load()
    out = []
    # An award whose estimated value is far below its bar can never be priced or
    # reported; dropping it here keeps ~150k awards' worth of state manageable.
    keep_ratio = 0.5
    for c in cands:
        k = (c.origin, c.dest, price_cabin(c.cabin))
        if k not in est_cache:
            est_cache[k] = model.estimate(*k)
        est = est_cache[k]
        taxes_usd = c.taxes * valuation.fx_rate(c.taxes_currency)
        # seats.aero reports 0 for some programs, and 0 is never real: every award
        # carries at least US departure tax. Left as zero it inflates CPP, always in
        # the deal's favour.
        taxes_basis = ""
        if taxes_usd <= 0:
            est_tax, taxes_basis = award_taxes.estimate(c.source, c.cabin, tax_table)
            taxes_usd = est_tax or 0.0
        floor = valuation.great_floor(c.cabin, c.program)
        est_cpp = valuation.compute_cpp(est.median_price, taxes_usd, c.points) or 0.0
        # P(cash fare is high enough for this award to clear the bar)
        s = Scored(c, taxes_usd, est, floor, est_cpp, est.prob_at_least(floor * c.points / 100 + taxes_usd))
        s.taxes_basis = taxes_basis
        s.held_miles = (program_balances or {}).get(c.program, 0)
        s.watch = [w for w in (watchlist or []) if w.matches(c)]
        if s.watch:
            bar = min(w.bar_for(c.cabin, c.program) for w in s.watch)
            s.p_watch = est.prob_at_least(bar * c.points / 100 + taxes_usd)
        if est_cpp < floor * keep_ratio and not s.watch and not s.bookable_now:
            continue
        out.append(s)
    return out


def _set_cash(s: Scored, cash: float) -> None:
    s.cash = cash
    s.cpp = valuation.compute_cpp(cash, s.taxes_usd, s.c.points)
    # Rank by dollars above what these points are normally worth, not above a flat
    # cabin bar: otherwise a program whose points are simply worth more wins by default.
    s.surplus = s.surplus_vs(s.baseline)


def _finalize_cash(s: Scored) -> None:
    """Value the award at the LOWER of the comparable one-way fare and half a round
    trip. Both inputs can arrive in either order (a round trip is priced first, then
    the fare is re-matched once the real stop count is known), so the choice is made
    here rather than at either call site.
    """
    if s.one_way_cash is None:
        return
    if s.round_trip_half is not None and s.round_trip_half < s.one_way_cash:
        s.cash_basis = (f"half of a {s.rt_stay_nights}-night round trip "
                        f"(the one-way fare is ${s.one_way_cash:,.0f})")
        _set_cash(s, s.round_trip_half)
    elif s.round_trip_half is None and s.rt_unavailable:
        # Not the one-way fare: that overstates a typical deal by ~1.25x, and when a
        # lookup outage hits every deal at once it decides which deals clear their bar.
        s.cash_basis = (f"estimated at {RT_HALF_ESTIMATE_RATIO:.0%} of the one-way fare "
                        f"(${s.one_way_cash:,.0f}), the typical half of a round trip, "
                        "since no round trip could be priced")
        _set_cash(s, s.one_way_cash * RT_HALF_ESTIMATE_RATIO)
    else:
        # Say WHY the one-way fare won. "Cheapest fare, any stops" alone covered
        # three different situations -- a round trip priced higher, none priced,
        # and none attempted -- which read identically but differ in how much
        # they flatter the deal.
        s.cash_basis = _one_way_basis(s)
        _set_cash(s, s.one_way_cash)


def _one_way_basis(s: Scored) -> str:
    base = s.quote_basis or "cheapest fare"
    if s.fare_reconciled:
        base += " on a nearby date, which priced lower than this one"
    if s.round_trip_half is not None:
        return f"{base} — cheaper than half a {s.rt_stay_nights}-night round trip"
    return f"{base} — no round trip checked, so this may flatter the deal"


def _apply_quote(s: Scored, q: cash_quotes.Quote, drop_pool: bool = False) -> bool:
    """Value the award against a comparable one-way fare. False if the quote has none.

    drop_pool: this date's fare replaces a fare pooled from nearby dates even when the
    pooled one is lower (fresh re-pricing; see reconcile_published).

    Until flight details confirm a true nonstop, compare against the cheapest
    fare at any number of stops -- the conservative choice, since a connecting
    award shouldn't get credit for a pricier nonstop-grade fare.
    """
    # Once the itinerary is known, match against the carriers actually flying it
    # rather than every carrier seats.aero listed as a possibility.
    carriers = _trip_carrier_codes(s) or s.c.airlines
    comp = cash_quotes.comparable_fare(q, s.nonstop, carriers)
    if comp is None:
        return False
    s.quote = q
    s.cash_approx, s.cash_basis, s.same_carrier_cash = q.approx, comp.basis, comp.same_carrier_price
    s.same_carrier_code = comp.same_carrier_code
    s.quote_basis = comp.basis
    s.own_one_way = comp.price
    # A cheaper fare pooled from a nearby date survives re-matching this date's fare
    # (the flight check redoes it once stops are known), as long as it came from the
    # same fare pool: until Nov 15 the check reset EWR-IST from a pooled $2,006 to its
    # own $3,536, so the dearer date led the card again. A confirmed nonstop is valued
    # on <=1-stop fares and must not keep an any-stops fare pooled before the check.
    keep_pool = (not drop_pool and s.fare_reconciled and s.one_way_cash is not None
                 and s.pooled_nonstop == _fare_pool(s) and s.one_way_cash < comp.price)
    if not keep_pool:
        s.fare_reconciled = False  # this date's own fare replaces any pooled one
        s.one_way_cash = comp.price
    _finalize_cash(s)
    return True


def _fare_pool(s: Scored) -> bool:
    """Which fares an award is compared with: True = at most 1 stop (a confirmed
    nonstop), False = any stops (connecting, or not checked yet)."""
    return s.nonstop is True


def _trip_carrier_codes(s: Scored) -> str:
    """Carrier codes from the confirmed flight numbers ("LO2084 EWR-KRK" -> LO)."""
    if not s.trip or not s.trip.flights:
        return ""
    codes = []
    for f in s.trip.flights:
        head = f.split()[0] if f.split() else ""
        code = "".join(ch for ch in head[:3] if ch.isalpha())[:2]
        if code and code not in codes:
            codes.append(code)
    return ",".join(codes)


def _pricing_priority(s: Scored) -> float:
    upside = s.p_great * s.c.points * max(s.est_cpp - s.floor, 0.1)
    if s.watch:
        upside = max(upside, s.p_watch * s.c.points * 0.1) * WATCH_PRIORITY_BOOST
    return upside


def _warn_on_source_drop(scan: dict, previous: dict, log) -> None:
    """A program quietly disappearing from the scan is otherwise invisible."""
    if scan.get("quota_exhausted"):
        return  # a short scan explains every "drop"; the quota warning already fired
    before = (previous.get("scan") or {}).get("per_source") or {}
    now = scan.get("per_source") or {}
    failed = {f.split("/")[0] for f in scan.get("failed") or []}
    for src, was in before.items():
        if src in failed or scan.get("aborted"):
            continue  # explained by the failure warning, not a drop in availability
        if was >= 100 and now.get(src, 0) < was * 0.5:
            log(f"::warning::{src} returned {now.get(src, 0):,} awards, down from {was:,} yesterday: "
                "the program may have dropped out of seats.aero or lost availability.")


def _warn_on_stale_training(rows: list[dict], log) -> None:
    """The fare model happily trains on months-old fares if quote collection stops."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=14)).strftime("%Y-%m-%dT%H:%M:%SZ")
    recent = sum(1 for r in rows if (r.get("at") or "") >= cutoff)
    if recent < 20:
        log(f"::warning::Only {recent} of {len(rows)} fares used to train the estimates are from the "
            "last two weeks; cash-price collection may have stopped.")


def _warn_on_health(price: dict, scan: dict, budget: int, log) -> None:
    """Loud warnings for the ways a run can look fine and still be useless."""
    live = price.get("live", 0) + price.get("watch_live", 0) + price.get("explore_live", 0)
    if live and price.get("no_fare", 0) / live > THROTTLE_ONE_WAY_EMPTY:
        log(f"::warning::{price['no_fare']} of {live} cash lookups returned no fare: "
            "Google may be blocking or serving empty pages.")
    if budget and live < 0.5 * budget and price.get("skipped_low_p", 0) > 1000:
        log(f"::warning::Only {live} of the per-run limit of {budget} Google lookups were made; "
            "this digest leans on reused fares.")
    if scan.get("rows") and scan.get("stale", 0) / scan["rows"] > 0.25:
        log(f"::warning::{scan['stale']:,} of {scan['rows']:,} seats.aero rows were past the "
            "freshness limit: its cache may be lagging.")


RETURN_SCAN_MIN_CALLS = 120  # don't start a return scan without headroom for it
RETURN_MIN_NIGHTS = 3
RETURN_MAX_NIGHTS = 21


def scan_return_legs(deals: list[Scored], config: dict, log=print) -> tuple[list, bool]:
    """Scan the way home for the destinations we are about to publish.

    The main scan only asks seats.aero for departures FROM your origins, so the
    return direction was never in it: every card said "no matching return award
    found in this scan" when the scan had never looked that way. A day's cards
    cover ~12 program/cabin combinations, so this costs tens of calls rather than
    a second full scan.
    """
    if not deals:
        return [], False
    dests = sorted({d.c.dest for d in deals})
    sources = sorted({d.c.source for d in deals})
    dates = [datetime.strptime(d.c.date, "%Y-%m-%d").date() for d in deals]
    cfg = {**config,
           "origins": dests, "destinations": list(config["origins"]),
           "cabins": sorted({d.c.cabin for d in deals}), "sources": sources,
           "start_date": (min(dates) + timedelta(days=RETURN_MIN_NIGHTS)).isoformat(),
           "end_date": (max(dates) + timedelta(days=RETURN_MAX_NIGHTS)).isoformat()}
    left = award_scanner.remaining_calls()
    if left is not None and left < RETURN_SCAN_MIN_CALLS:
        log(f"Skipping the return-leg scan: only {left} seats.aero calls left today.")
        return [], False
    try:
        cands, stats = award_scanner.scan(cfg, extra_sources=sources)
    except (seats_aero.SearchFailed, seats_aero.NotConfigured) as e:
        log(f"Return-leg scan failed ({e}); cards will say returns weren't checked.")
        return [], False
    # A scan cut short by the quota or the page cap covered only some routes, so it
    # can't support "there is no return award" on the ones it never reached.
    complete = not (stats.get("quota_exhausted") or stats.get("truncated")
                    or stats.get("failed") or stats.get("aborted"))
    log(f"Return legs: {len(cands):,} awards home from {len(dests)} destinations "
        f"in {stats['calls']} calls" + ("" if complete else " (cut short: partial coverage)"))
    return cands, complete


RETURN_POINTS_WARN_MULTIPLE = 2.0  # a return this many times the outbound's points is flagged
RETURN_TAXES_WARN_USD = 300  # ...as is one whose taxes exceed both this and 3x the outbound's


def _return_note(d: Scored, points: int, taxes_usd: float) -> str:
    """Say when the only return found is a poor pairing, so the round-trip total isn't
    read as the trip's real cost (JFK-ANU: 9,500 out, 100,000 back)."""
    if points >= RETURN_POINTS_WARN_MULTIPLE * d.c.points:
        return (f"the return costs {points / d.c.points:.0f}x the outbound's points; "
                "other dates or programs are likely cheaper")
    if taxes_usd > max(RETURN_TAXES_WARN_USD, 3 * d.taxes_usd):
        return f"high fees on the way back (${taxes_usd:,.0f}); another program may avoid them"
    return ""


def attach_return_options(deals: list[Scored], scored: list[Scored],
                          extra_candidates: list | None = None) -> int:
    """Pair each reported one-way with a matching return award.

    Answers the obvious question a one-way deal raises: what would the whole trip
    cost on points?
    """
    tax_table = award_taxes.load()

    def taxes_for(c) -> float:
        usd = c.taxes * valuation.fx_rate(c.taxes_currency)
        if usd <= 0:
            usd = award_taxes.estimate(c.source, c.cabin, tax_table)[0] or 0.0
        return usd

    index: dict[tuple, list[tuple]] = {}
    for s in scored:
        if s.c.seats >= 0:
            index.setdefault((s.c.source, s.c.origin, s.c.dest, s.c.cabin), []).append((s.c, s.taxes_usd))
    for c in extra_candidates or []:
        index.setdefault((c.source, c.origin, c.dest, c.cabin), []).append((c, taxes_for(c)))
    found = 0
    for d in deals:
        out_date = datetime.strptime(d.c.date, "%Y-%m-%d").date()
        window = [(out_date + timedelta(days=RETURN_MIN_NIGHTS)).isoformat(),
                  (out_date + timedelta(days=RETURN_MAX_NIGHTS)).isoformat()]
        options = [r for r in index.get((d.c.source, d.c.dest, d.c.origin, d.c.cabin), [])
                   if window[0] <= r[0].date <= window[1]]
        if not options:
            continue
        cand, taxes_usd = min(options, key=lambda r: r[0].points)
        d.return_option = {"date": cand.date, "points": cand.points,
                           "taxes_usd": round(taxes_usd, 2), "program": cand.program,
                           "round_trip_points": d.c.points + cand.points,
                           "note": _return_note(d, cand.points, taxes_usd)}
        found += 1
    return found


def estimate_drift(errors: list[float]) -> dict:
    """Median and 90th-percentile error of the fare model against fresh real fares."""
    if not errors:
        return {}
    xs = sorted(errors)
    return {"n": len(xs), "median_pct": round(xs[len(xs) // 2] * 100, 1),
            "p90_pct": round(xs[min(int(len(xs) * 0.9), len(xs) - 1)] * 100, 1)}


def price_promising(scored: list[Scored], max_lookups: int, log=print, max_watch_lookups: int = 0,
                    watchlist: list[WatchEntry] | None = None) -> dict:
    """Attach real fares, spending live lookups on the highest expected value first.

    Watchlist matches get a first pass with their own budget, shared ROUND-ROBIN
    across entries (otherwise one entry with thousands of matches, like the
    Caribbean, takes it all). Then everything competes for max_lookups.
    """
    stats = {"cached": 0, "live": 0, "watch_live": 0, "explore_live": 0, "no_fare": 0, "failed": 0,
             "skipped_low_p": 0, "retried": 0, "recovered": 0, "estimate_errors": []}
    state = {"quotes": cash_quotes.load(), "stop": False, "empty": {}}
    if max_watch_lookups:
        groups = [[s for s in scored if any(x is w for x in s.watch)] for w in (watchlist or [])]
        groups.append([s for s in scored if s.bookable_now])  # awards you can book with miles already held
        queues = [sorted(g, key=lambda s: -_pricing_priority(s)) for g in groups if g]
        spent = 0
        while queues and spent < max_watch_lookups and not state["stop"]:
            for q in list(queues):
                while q:  # advance this entry until it spends one live lookup (cached/skipped are free)
                    if _price_one(q.pop(0), state, stats, log) == "live":
                        spent += 1
                        break
                if not q:
                    queues.remove(q)
                if spent >= max_watch_lookups or state["stop"]:
                    break
        stats["watch_live"], stats["live"] = stats["live"], 0
    explore_budget = int(max_lookups * EXPLORE_SHARE)
    if explore_budget:
        stats["explore_live"] = _explore_pass(scored, explore_budget, state, stats, log)
    live = 0
    for s in sorted((s for s in scored if s.cash is None), key=lambda s: -_pricing_priority(s)):
        if state["stop"]:
            break
        if live >= max_lookups:
            _price_one(s, state, stats, log, allow_live=False)
            continue
        if _price_one(s, state, stats, log) == "live":
            live += 1
    stats["live"] = live
    _retry_empty_one_ways(scored, state, stats, log)
    return stats


def _retry_empty_one_ways(scored: list[Scored], state: dict, stats: dict, log) -> None:
    """Ask Google once more for the one-way fares that came back empty this run.

    Empties come in bursts and are often false (Oct 17: 119 of 254 empty in the run;
    the probe re-asking a run's empties priced 27 of 30), and an award with no fare is
    never considered. One lookup per flight date, in the order they were first asked
    (highest pricing priority first), spaced out like the round-trip retries.
    """
    if state["stop"] or not state["empty"]:
        return
    recovered: set[tuple] = set()
    for key in list(state["empty"])[:ONE_WAY_RETRY_MAX]:
        if stats["retried"] and ONE_WAY_RETRY_PAUSE_S:
            time.sleep(ONE_WAY_RETRY_PAUSE_S)
        stats["retried"] += 1
        try:
            q = cash_quotes.get_quote(*key, refresh=True)
        except (cash_quotes.OutOfWindow, flight_search.NotConfigured, flight_search.SearchFailed):
            continue
        if q is None or q.price_usd is None:
            continue
        # Drop the empty answer, or find_cached keeps returning it ahead of the new fare.
        state["quotes"] = [r for r in state["quotes"]
                           if (r["origin"], r["dest"], r["date"], r["cabin"]) != key]
        state["quotes"].append({k: v for k, v in q.__dict__.items() if k != "approx"})
        recovered.add(key)
    stats["recovered"] = len(recovered)
    for s in scored:
        if s.cash is None and _quote_key(s) in recovered:
            _price_one(s, state, stats, log, allow_live=False)
    log(f"One-way retries: {stats['recovered']} of {stats['retried']} empty lookups priced "
        f"on a second try ({len(state['empty'])} came back empty)")


def _quote_key(s: Scored) -> tuple:
    return (s.c.origin, s.c.dest, s.c.date, price_cabin(s.c.cabin))


def reuse_holdout(scored: list[Scored], budget: int, log=print) -> dict:
    """Price a few dates next to an existing fresh quote, to measure what reuse costs.

    Reused quotes are never otherwise re-checked, so the error they introduce is
    invisible: saved quotes contain no same-route pairs within a week to compare.
    """
    quotes = cash_quotes.load()
    errors: list[float] = []
    seen_cells: set[tuple] = set()
    for s in scored:
        if len(errors) >= budget:
            break
        cell = (s.c.origin, s.c.dest, price_cabin(s.c.cabin))
        if cell in seen_cells:
            continue
        borrowed = cash_quotes.find_cached(quotes, s.c.origin, s.c.dest, s.c.date, price_cabin(s.c.cabin))
        if borrowed is None or not borrowed.approx or borrowed.price_usd is None:
            continue  # only interesting where a nearby-date quote would have been used
        try:
            fresh = cash_quotes.get_quote(s.c.origin, s.c.dest, s.c.date, price_cabin(s.c.cabin),
                                          allow_approx=False)
        except (cash_quotes.OutOfWindow, flight_search.NotConfigured, flight_search.SearchFailed):
            continue
        if fresh is None or fresh.price_usd is None:
            continue
        seen_cells.add(cell)
        errors.append(abs(fresh.price_usd - borrowed.price_usd) / fresh.price_usd)
    if not errors:
        return {}
    xs = sorted(errors)
    out = {"n": len(xs), "median_pct": round(xs[len(xs) // 2] * 100, 1),
           "max_pct": round(xs[-1] * 100, 1)}
    log(f"Reuse check: a borrowed fare was off by {out['median_pct']}% at the median, "
        f"{out['max_pct']}% at worst ({out['n']} samples)")
    return out


def _explore_pass(scored: list[Scored], budget: int, state: dict, stats: dict, log) -> int:
    """Spend part of the budget on route+cabin cells with no recent quote.

    The normal gate only prices awards the model already rates highly, so it never
    learns where it is wrong, and a fare spike on a route it rates cheap stays
    invisible. This samples the least-known cells: one award per cell, largest
    uncertainty x points first.
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(days=EXPLORE_STALE_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    recent = {(q["origin"], q["dest"], q["cabin"]) for q in state["quotes"]
              if q.get("fetched_at", "") >= cutoff}
    best_per_cell: dict[tuple, Scored] = {}
    for s in scored:
        if s.cash is not None:
            continue
        cell = (s.c.origin, s.c.dest, price_cabin(s.c.cabin))
        if cell in recent:
            continue
        cur = best_per_cell.get(cell)
        if cur is None or s.est.sigma_log * s.c.points > cur.est.sigma_log * cur.c.points:
            best_per_cell[cell] = s
    spent = 0
    for s in sorted(best_per_cell.values(), key=lambda s: -(s.est.sigma_log * s.c.points)):
        if spent >= budget or state["stop"]:
            break
        before = stats["live"]
        if _price_one(s, state, stats, log, force=True) == "live":
            spent += 1
        stats["live"] = before  # counted separately so the main pass keeps its budget
    if spent:
        log(f"Explored {spent} route/cabin(s) with no quote in the last {EXPLORE_STALE_DAYS} days")
    return spent


def _price_one(s: Scored, state: dict, stats: dict, log, allow_live: bool = True,
               force: bool = False) -> str:
    """Price one candidate from cache or live. Returns "cached", "live", or "skipped"."""
    if s.cash is not None:
        return "skipped"
    q = cash_quotes.find_cached(state["quotes"], s.c.origin, s.c.dest, s.c.date, price_cabin(s.c.cabin))
    if q is not None:
        if q.price_usd is not None:
            _apply_quote(s, q)
            stats["cached"] += 1
        return "cached"
    if not allow_live:
        return "skipped"
    if not force and (s.p_great < MIN_P_GREAT_TO_PRICE
                      and not (s.watch and s.p_watch >= MIN_P_WATCH_TO_PRICE)
                      and not (s.bookable_now and s.p_great >= MIN_P_WATCH_TO_PRICE)):
        stats["skipped_low_p"] += 1
        return "skipped"
    try:
        q = cash_quotes.get_quote(s.c.origin, s.c.dest, s.c.date, price_cabin(s.c.cabin))
        if q is not None:  # keep the in-memory cache current without re-reading the whole file
            state["quotes"].append({k: v for k, v in q.__dict__.items() if k != "approx"})
    except cash_quotes.OutOfWindow:
        return "skipped"
    except (flight_search.NotConfigured, flight_search.SearchFailed) as e:
        stats["live"] += 1
        stats["failed"] += 1
        # Stop early only if EVERY attempt so far has failed (e.g. Google blocked the scraper).
        # Tracked in `state`, not by comparing counters: _explore_pass takes its lookups
        # back out of stats["live"], so one failed exploration lookup made failed > live
        # for the rest of the run and this stop could never fire.
        if stats["failed"] >= 5 and not state.get("live_answered"):
            log(f"Cash lookups failing ({e}); stopping.")
            state["stop"] = True
        return "live"
    stats["live"] += 1
    state["live_answered"] = True  # Google answered (a fare or "no flights")
    if q is None or q.price_usd is None:
        stats["no_fare"] += 1
        state.setdefault("empty", {})[_quote_key(s)] = True
    else:
        # Fresh fare for an award the model had estimated: track how far off it was,
        # so drift in the estimates (which decide what gets priced) shows up early.
        if s.est.median_price > 0:
            stats.setdefault("estimate_errors", []).append(
                abs(q.price_usd - s.est.median_price) / s.est.median_price)
        _apply_quote(s, q)
    return "live"


# ── round trip ───────────────────────────────────────────────────────────────
def apply_round_trip(s: Scored, rt_cache: dict, today: date_cls | None = None) -> bool:
    """Value the award against min(one-way fare, half a round trip).

    Uses a 7-night stay, or a shorter one when the 7-night return is past the
    booking window. A one-way-only valuation is usually too generous, so when no
    round trip can be priced the fare is estimated from the one-way fare
    (RT_HALF_ESTIMATE_RATIO) and the deal is marked and ranked down.
    """
    if s.cash is None:
        return False
    stays = _rt_stays(s, today)
    if not stays:
        return _mark_rt_unavailable(s)
    # A shorter stay the end-of-run retry already priced is a real round trip: use it
    # rather than re-reading the empty 7-night answer (Oct 29: EWR-PVG published as
    # "no round trip" next to a 4-night half it had found).
    for n in stays:
        if rt_cache.get(_rt_key(s, n)):
            return _use_round_trip(s, rt_cache[_rt_key(s, n)], n)
    stay = stays[0]
    key = _rt_key(s, stay)
    if key not in rt_cache:
        rt_cache[key] = _fetch_round_trip(s, stay)
    return _use_round_trip(s, rt_cache[key], stay)


def _rt_stays(s: Scored, today: date_cls | None = None) -> list[int]:
    today = today or datetime.now(timezone.utc).date()
    depart = datetime.strptime(s.c.date, "%Y-%m-%d").date()
    return [n for n in ROUND_TRIP_FALLBACK_STAYS
            if (depart + timedelta(days=n) - today).days <= cash_quotes.MAX_LOOKAHEAD_DAYS]


def _rt_key(s: Scored, stay: int) -> tuple:
    return (s.c.origin, s.c.dest, s.c.date, price_cabin(s.c.cabin), stay)


def _fetch_round_trip(s: Scored, stay: int):
    ret = datetime.strptime(s.c.date, "%Y-%m-%d").date() + timedelta(days=stay)
    try:
        return flight_search.search_round_trip_offers(
            s.c.origin, s.c.dest, s.c.date, ret.isoformat(), price_cabin(s.c.cabin))
    except flight_search.SearchFailed:
        return None


def _mark_rt_unavailable(s: Scored) -> bool:
    s.rt_unavailable = True
    s.round_trip_half = None  # a half from another stay or an earlier check isn't this one
    _finalize_cash(s)  # values it at the estimate rather than the one-way fare
    return False


def _use_round_trip(s: Scored, offers, stay: int) -> bool:
    if not offers:
        return _mark_rt_unavailable(s)
    pool = ([o for o in offers if o.stops <= 1] if s.nonstop else offers) or offers
    s.round_trip_half = min(o.price_usd for o in pool) / 2
    s.rt_stay_nights = stay
    s.rt_unavailable = False
    _finalize_cash(s)
    return True


def _log_google_lookups(log) -> None:
    """When the empty Google answers happened, so a throttled run shows its shape.

    One line per run: per UTC minute, one-way then round-trip lookups as
    priced/total. Oct 10-11 2026 the empties bunched in the busiest minute; this
    is how to tell whether the pauses after an empty answer (flight_search) help.
    """
    by_minute: dict[str, dict[str, list[int]]] = {}
    for minute, kind, ok in flight_search.lookup_log():
        cell = by_minute.setdefault(minute, {"one-way": [0, 0], "round-trip": [0, 0]})[kind]
        cell[0] += ok
        cell[1] += 1
    if not by_minute:
        return
    parts = [f"{m} {c['one-way'][0]}/{c['one-way'][1]} {c['round-trip'][0]}/{c['round-trip'][1]}"
             for m, c in by_minute.items()]
    log("Google lookups by minute (one-way, round-trip; priced/total): " + " · ".join(parts))
    b = flight_search.backoff_stats()
    log(f"Paused {b['pauses']} time(s) after empty Google answers, {b['waited_s']:.0f} s in all")


def google_coverage(price: dict, rt_cache: dict) -> dict:
    """How many Google lookups came back with a fare, for the digest and `make audit`."""
    return {
        "one_way": price.get("live", 0) + price.get("watch_live", 0) + price.get("explore_live", 0),
        # Still empty after the end-of-run retry: what was actually missing.
        "one_way_empty": price.get("no_fare", 0) - price.get("recovered", 0),
        "one_way_recovered": price.get("recovered", 0),
        "round_trips": len(rt_cache),
        "round_trips_priced": sum(1 for v in rt_cache.values() if v),
    }


def throttle_note(cov: dict) -> str | None:
    """A warning when Google left too many lookups empty for the list to be complete.

    Values stay honest on such a day (cards without a round trip are estimated and
    flagged), but fewer awards get priced, so a quiet email may mean missed deals.
    """
    ow, ow_empty = cov.get("one_way", 0), cov.get("one_way_empty", 0)
    rt, rt_priced = cov.get("round_trips", 0), cov.get("round_trips_priced", 0)
    ow_bad = ow and ow_empty / ow > THROTTLE_ONE_WAY_EMPTY
    rt_bad = rt and rt_priced / rt < THROTTLE_RT_PRICED_MIN
    if not (ow_bad or rt_bad):
        return None
    return (f"Google Flights limited today's lookups: {ow_empty} of {ow} one-way fares and "
            f"{rt - rt_priced} of {rt} round trips came back empty. The deals here are priced on "
            "real fares, but fewer awards were priced than usual, so good ones may be missing.")


def rt_outage_note(deals: list[dict]) -> str | None:
    """A warning when too many published deals are valued on an estimated fare.

    Each card already says so, but a run where most round-trip lookups failed
    changes how far the whole list can be trusted, which one card can't convey.
    """
    estimated = sum(1 for d in deals if d.get("rt_unavailable"))
    if not deals or estimated <= RT_OUTAGE_SHARE * len(deals):
        return None
    return (f"Google Flights returned no round-trip fare for {estimated} of these {len(deals)} "
            f"deals, so their values are estimates ({RT_HALF_ESTIMATE_RATIO:.0%} of the one-way "
            "fare, the typical ratio). Check the cash fare before you transfer.")


def retry_round_trips(deals: list[Scored], rt_cache: dict, log=print,
                      max_lookups: int = RT_RETRY_MAX, pause_s: float | None = None) -> dict:
    """Second attempt at the round trips that failed, for the deals about to be published.

    Google's empty answers come in bursts (Sep 27: 40 of 48 round-trip checks came
    back empty, then worked minutes later from another machine), so a failure early
    in the run says little about the same query at the end of it. Each deal tries
    its usual stay again, then the shorter ones, which are different queries.
    """
    pause_s = RT_RETRY_PAUSE_S if pause_s is None else pause_s
    stats = {"retried": 0, "recovered": 0}
    for s in deals:
        if not s.rt_unavailable or s.round_trip_half is not None or s.cash is None:
            continue
        for stay in _rt_stays(s):
            key = _rt_key(s, stay)
            if rt_cache.get(key):
                break  # priced already, via another deal on the same flight
            if stats["retried"] >= max_lookups:
                break
            if stats["retried"] and pause_s:
                time.sleep(pause_s)
            stats["retried"] += 1
            rt_cache[key] = _fetch_round_trip(s, stay)
            if rt_cache[key]:
                break
        for stay in _rt_stays(s):
            if rt_cache.get(_rt_key(s, stay)):
                _use_round_trip(s, rt_cache[_rt_key(s, stay)], stay)
                stats["recovered"] += 1
                break
    if stats["retried"]:
        log(f"Round-trip retries: {stats['recovered']} of the failed checks recovered "
            f"({stats['retried']} lookups)")
    return stats


# ── trip details ─────────────────────────────────────────────────────────────
def attach_trips(scored: list[Scored], cache: dict, log=None, budget: int | None = None) -> None:
    """Fetch flight-level detail (1 seats.aero call per award, cached per run).

    Budgeted: a long watchlist multiplies the candidate set (one entry adds up to
    WATCH_DEALS_PER_ENTRY + 4 awards to verify), and the daily quota is shared
    with the user's own searches. Past the budget, deals stay unverified and say
    so rather than quietly spending the rest of the day's calls.
    """
    for s in scored:
        if s.trip is not None:
            continue
        k = (s.c.id, s.c.cabin, s.c.points)
        if k not in cache:
            if cache.get("__stop__") or _trip_calls(cache) >= (budget or MAX_TRIP_LOOKUPS):
                cache.setdefault("__stop__", True)
                _mark_unchecked(s)  # flagged and kept, NOT treated as gone
                continue
            try:
                cache[k] = award_trips.fetch(s.c.id, s.c.cabin, s.c.points)
            except award_trips.QuotaExhausted as e:
                cache["__stop__"] = True
                if log:
                    log(f"::warning::seats.aero rate-limited trip lookups ({e}): the rest of this "
                        "run's deals are published unverified and flagged as such.")
                _mark_unchecked(s)
                continue
            except award_trips.LookupFailed:
                cache[k] = "failed"  # don't retry within a run, don't call it gone either
        s.trip_checked = True
        s.trip_unverified = cache[k] == "failed"
        s.trip = None if s.trip_unverified else cache[k]
        CARD_CHECKS[s.group_key] = CARD_CHECKS.get(s.group_key, 0) + 1
        if s.trip is not None:
            ROUTE_NONSTOP_SEEN[s.route_key] = ROUTE_NONSTOP_SEEN.get(s.route_key, False) or s.trip.nonstop
        if s.trip is not None and s.quote is not None:
            _apply_quote(s, s.quote)  # redo the fare match now that the real stop count is known


def _mark_unchecked(s: Scored) -> None:
    """Out of budget or rate-limited: the award is unverified, not gone.

    still_bookable drops anything with trip=None that wasn't marked, so skipping
    these silently deleted them from the digest -- the opposite of publishing them
    with "flights and seats not confirmed".
    """
    s.trip_checked = True
    s.trip_unverified = True
    s.trip = None


def _trip_calls(cache: dict) -> int:
    return sum(1 for k in cache if k != "__stop__")


def still_bookable(s: Scored, sources_reporting_seats: set[str]) -> bool:
    """Re-check an award against seats.aero right now: the scan's data can be days old.

    Drops awards that are gone, that have repriced above what the scan saw, or
    that show 0 seats left in a program that does report seat counts (American
    and some others always report 0, meaning "unknown").
    """
    if s.trip_unverified:
        return True  # couldn't check; keep it, flagged, rather than pretending it's gone
    if s.trip is None:
        return False
    if not s.trip.price_matches:
        return False
    # Both checks matter: the scan started reporting American seats around Nov 6,
    # but its trip details still give 0 on every itinerary, so trusting the scan
    # alone dropped every American award checked (42 of 42, Nov 6-16).
    return not (s.trip.seats == 0 and s.trip.seats_known
                and s.c.source in sources_reporting_seats)


# ── ranking ──────────────────────────────────────────────────────────────────
def group_leaders(scored: list[Scored], bar_fn=None) -> list[Scored]:
    """Best award per destination+cabin that clears its bar; the rest of the group
    becomes other_dates (same program+origin) or alternatives."""
    bar_fn = bar_fn or (lambda s: s.floor)
    # No seat-count filter: the scanner only keeps awards seats.aero marks available, and
    # some programs (e.g. American) always report 0 remaining seats, meaning "unknown".
    confirmed = [s for s in scored if s.cpp is not None and s.cpp >= bar_fn(s)]
    best: dict[tuple, Scored] = {}
    seen: dict[tuple, set] = {}
    # The leader is whichever option is worth most for the points you'd actually
    # spend, after quality discounts and a nonstop preference (choice_value); the
    # groups are then ranked by surplus as before.
    # Ties (typically two dates both at the fare cap) go to the one whose fare is
    # less inflated: the card should show the date that's good at a normal price.
    # Past a card's check cap, an option nobody checked can't lead it over one that
    # was checked (`_past_check_cap` sorts first). The 0.6 discount in choice_value
    # alone was soft: a checked mixed-cabin (x0.4) or airport-change (x0.5) option
    # still lost to it, so each round checked one more date (Nov 13-14: EWR-CAI 8
    # times, all 12 rounds).
    for s in sorted(confirmed, key=lambda s: (_past_check_cap(s), -s.choice_value, s.fare_spike or 0)):
        g = best.get(s.group_key)
        combo = (s.c.source, s.c.origin)
        if g is None:
            best[s.group_key], seen[s.group_key] = s, {combo}
            s.other_dates, s.alternatives, s.alt_awards = [], [], []
        elif combo == (g.c.source, g.c.origin):
            if s.c.date != g.c.date and s.c.date not in g.other_dates:
                g.other_dates.append(s.c.date)
        elif combo not in seen[s.group_key]:
            seen[s.group_key].add(combo)
            g.alt_awards.append(s)
            g.alternatives.append(_alt_line(s, g))
    # Ties broken by rank_value, which discounts unchecked awards: otherwise the
    # tie order follows the choice sort above, where an unchecked award has no stop
    # discount yet, and selection would keep picking unchecked cards over checked
    # ones -- a seats.aero lookup each.
    leaders = sorted(best.values(), key=lambda s: (-s.rank_surplus_vs(bar_fn(s)), -s.rank_value))
    for s in leaders:
        s.other_dates.sort()
        s.alternatives, s.alt_awards = s.alternatives[:3], s.alt_awards[:3]
    return leaders


def _past_check_cap(s: Scored) -> bool:
    """Never checked, on a card that has already used its MAX_EXPLORE_PER_CARD checks.
    Within a card, every checked option that clears its bar comes before these."""
    return (s.trip is None and not s.trip_checked
            and CARD_CHECKS.get(s.group_key, 0) >= MAX_EXPLORE_PER_CARD)


def _alt_line(s: Scored, leader: Scored) -> str:
    """One alternatives entry. Names the date: the alternative is the best award in
    its program, which is often not on the leader's day, so "70,000 fewer points"
    alone read as the same flight for less."""
    # Alternatives aren't sorted by points, so one that costs FEWER points can sit
    # below the leader; for most bookings that is the better option.
    fewer = (f" — {leader.c.points - s.c.points:,} fewer points"
             if s.c.points < leader.c.points else "")
    day = datetime.strptime(s.c.date, "%Y-%m-%d")
    when = "same day" if s.c.date == leader.c.date else (
        f"{day:%b} {day.day}" + (f", {day.year}" if s.c.date[:4] != leader.c.date[:4] else ""))
    return f"{s.c.origin} via {s.c.program}, {when}: {s.c.points:,} pts ({s.cpp:.2f}¢ one-way){fewer}"


def promote_better_alternatives(deals: list[Scored], scored: list[Scored], rt_cache: dict | None,
                                trip_cache: dict | None, sources_reporting_seats: set[str],
                                round_trip: bool, bar_fn=None, log=None, fresh: bool = False,
                                stats: dict | None = None) -> dict[int, Scored]:
    """Re-check each published deal against its alternatives once fares have settled.

    The program is chosen inside the selection loop, but fresh re-pricing and fare
    reconciliation move the leader's fare afterwards, so the choice can go stale:
    JFK-EDI published United 115,000 (~110k Chase) when Alaska 45,000 (Bilt) was
    worth more by then in the points you'd actually spend. An alternative that now
    looks better gets the same checks the leader had (round trip, live seats.aero)
    before it replaces the leader. Returns {id(old leader): new leader}.

    fresh=True also re-prices the alternative on its exact date and pools it with this
    run's nearby fares, as the leader was: this runs after fresh re-pricing, so until
    Nov 15 a swapped-in card published on whatever fare it had, often an earlier
    day's. `stats` collects the lookups spent here.
    """
    bar_fn = bar_fn or (lambda s: s.floor)
    swaps: dict[int, Scored] = {}
    calls_before = _trip_calls(trip_cache) if trip_cache is not None else 0
    repriced = {"repriced": 0, "changed": 0, "failed": 0, "retried": 0}
    for d in deals:
        if d.choice_value is None:
            continue
        for a in sorted((a for a in d.alt_awards if a.choice_value is not None
                         and a.choice_value > d.choice_value),
                        key=lambda a: -a.choice_value)[:2]:
            if round_trip and rt_cache is not None:
                apply_round_trip(a, rt_cache)
            if fresh and a.cash is not None:
                r = reprice_fresh([a], log=lambda *_: None)
                for k in repriced:
                    repriced[k] += r.get(k, 0)
                reconcile_published([a], scored, log=lambda *_: None)
                if (a.cpp is None or a.cpp < bar_fn(a)
                        or a.choice_value is None or a.choice_value <= d.choice_value):
                    continue  # checking its flights can only lower it further
            if trip_cache is not None and a.trip is None and not a.trip_checked:
                attach_trips([a], trip_cache, log=log)
            if trip_cache is not None and not still_bookable(a, sources_reporting_seats):
                a.dropped = True
                continue
            if (a.cpp is None or a.cpp < bar_fn(a) or a.unverified
                    or a.choice_value is None or a.choice_value <= d.choice_value):
                continue
            a.alt_awards = [d] + [x for x in d.alt_awards if x is not a]
            a.alternatives = [_alt_line(x, a) for x in a.alt_awards][:3]
            a.alt_awards = a.alt_awards[:3]
            a.other_dates = sorted({x.c.date for x in scored
                                    if (x.c.source, x.c.origin, x.group_key) == (a.c.source, a.c.origin, a.group_key)
                                    and x.c.date != a.c.date and not x.dropped
                                    and x.cpp is not None and x.cpp >= bar_fn(x)})
            swaps[id(d)] = a
            if log:
                log(f"Switched {d.c.dest} {d.c.cabin} from {d.c.origin} via {d.c.program} to "
                    f"{a.c.origin} via {a.c.program}: worth more in the points you'd actually spend")
            break
    lookups = (_trip_calls(trip_cache) - calls_before) if trip_cache is not None else 0
    if stats is not None:
        stats["trip_lookups"] = stats.get("trip_lookups", 0) + lookups
        for k, v in repriced.items():
            stats[k] = stats.get(k, 0) + v
    if log and (lookups or repriced["repriced"] or repriced["failed"]):
        log(f"Alternatives: {len(swaps)} switched, {lookups} seats.aero lookup(s), "
            f"{repriced['repriced']} re-priced fresh ({repriced['failed']} unavailable)")
    return swaps


def _cap_per_program(leaders: list[Scored], cap: int) -> list[Scored]:
    seen: dict[str, int] = {}
    out = []
    for s in leaders:
        n = seen.get(s.c.source, 0)
        if n < cap:
            seen[s.c.source] = n + 1
            out.append(s)
    return out


def is_premium(d) -> bool:
    """Business and first. Premium economy sits with economy: it is a cabin you'd
    plausibly buy, and its fares are a small multiple of economy rather than the
    median 3.9x business commands."""
    cabin = d.c.cabin if isinstance(d, Scored) else d.get("cabin", "")
    return cabin in ("BUSINESS", "FIRST")


def pick_top(leaders: list[Scored], top: int, min_economy: int | None = None) -> list[Scored]:
    """Half the slots to each cabin group, so they don't compete on one dollar axis.

    A business award is valued against a business fare, which runs a median 3.9x
    the economy fare on the same route and date -- so ranking by dollars saved,
    premium wins every time, whether or not you would ever have bought that cabin.
    The two groups are chosen separately and reported separately.
    """
    if min_economy is None:
        min_economy = max(1, top // 2)
    # The per-program cap applies within each group, or one program's business deals
    # would consume the cap before economy is considered at all.
    premium = _cap_per_program([s for s in leaders if is_premium(s)], MAX_PER_PROGRAM)
    economy = _cap_per_program([s for s in leaders if not is_premium(s)], MAX_PER_PROGRAM)
    n_econ = min(len(economy), min_economy)
    picked = premium[: max(top - n_econ, 0)] + economy[: top - min(len(premium), max(top - n_econ, 0))]
    return sorted(picked, key=lambda s: -s.rank_value)[:top]


# A quote older than this is asked again before publishing. Until Oct 18 the re-price
# reused any exact-date quote within the normal reuse age (2-7 days): 10-22 of ~30
# published cards a day (Oct 7-18) carried an earlier day's fare, and JFK-PUJ was
# emailed at Oct 16's $229 when Google said $154. 6 h covers anything this run priced.
FRESH_QUOTE_MAX_AGE_DAYS = 0.25
FRESH_RETRY_MAX = 40  # fresh lookups that came back empty, asked once more at the end
FRESH_RETRY_PAUSE_S = 2.0


def reprice_fresh(deals: list[Scored], log=print) -> dict:
    """Re-price each reported deal on its exact date with a fare from this run.

    Reported deals are selected precisely because their fare came in high, and most
    are priced from a quote borrowed from a nearby date: re-checking 9 top deals by
    hand found all 9 lower, one by 68% (a 5.52c "deal" was really 1.36c). This is
    ~50 free lookups and removes the single largest error in the digest.
    """
    stats = {"repriced": 0, "changed": 0, "failed": 0, "retried": 0}

    def _fresh(s: Scored, retry: bool = False) -> bool | None:
        """True if priced; False if the answer was empty (worth asking again); None if
        it can't be asked (outside Google's date window, or no flight source)."""
        try:
            # refresh on the retry: an empty answer may have been saved a moment ago,
            # and the cache would hand it back without asking Google.
            q = cash_quotes.get_quote(s.c.origin, s.c.dest, s.c.date, price_cabin(s.c.cabin),
                                      allow_approx=False, max_age_days=FRESH_QUOTE_MAX_AGE_DAYS,
                                      refresh=retry)
        except (cash_quotes.OutOfWindow, flight_search.NotConfigured):
            return None
        except flight_search.SearchFailed:
            return False
        if q is None or q.price_usd is None:
            return False
        before = s.cash
        # This run's fare for the exact date replaces a fare pooled before selection,
        # which may be an earlier day's; reconcile_published re-pools fresh fares.
        if not _apply_quote(s, q, drop_pool=True):  # keeps the round-trip floor
            return False  # no comparable fare in the answer: not re-checked
        stats["repriced"] += 1
        if before and abs(s.cash - before) / before > 0.05:
            stats["changed"] += 1
        return True

    empty = []
    for s in deals:
        if s.cash is None:
            continue
        got = _fresh(s)
        if got is None:
            stats["failed"] += 1
        elif not got:
            empty.append(s)
    # Asked once more, spaced: Google's empties come in bursts (Nov 13-14, 8-10 of ~28
    # published cards kept an earlier day's fare after one empty answer).
    for i, s in enumerate(empty[:FRESH_RETRY_MAX]):
        if i and FRESH_RETRY_PAUSE_S:
            time.sleep(FRESH_RETRY_PAUSE_S)
        stats["retried"] += 1
        if not _fresh(s, retry=True):
            stats["failed"] += 1
    stats["failed"] += max(len(empty) - FRESH_RETRY_MAX, 0)
    if stats["repriced"] or stats["failed"]:
        log(f"Fresh re-pricing of the shortlist: {stats['repriced']} re-checked, "
            f"{stats['changed']} moved more than 5%, {stats['failed']} unavailable"
            + (f" ({stats['retried']} asked twice)" if stats["retried"] else ""))
    return stats


def _section_key(s: Scored) -> tuple:
    return (s.c.source, s.c.origin, s.c.dest, s.c.cabin)


REPEAT_BETTER_CPP = 1.15  # a re-sent route must be worth this much more per point...
REPEAT_FEWER_POINTS = 0.9  # ...or cost this share of the points or less
# Oct 6-13: the 3 emailed cards that fell below their bar at the next day's fares had
# all cleared it by under 10%; none of the cards with 10%+ fell. A thinner card is
# still listed, but only emailed once it clears its bar by this much.
# Dec 18 (user's call): 1.10 -> 1.20, and USUAL_FARE_MARGIN added. Live re-price of the 19
# new emailed cards Nov 16-Dec 16: 3 of the 5 under 1.20x fell below the bar within 6-11
# days; 1 of the 14 at 1.20x+ did (JFK-BCN, 1.006x at the usual fare). Replay: withholds
# all 4 that fell and 2 that held (19 -> 13 emails).
EMAIL_MARGIN = 1.20
USUAL_FARE_MARGIN = 1.10  # the margin at the route's usual fare (`cpp_at_typical`)


def worth_emailing(d: dict) -> bool:
    """Clears its bar by EMAIL_MARGIN, clears it at the route's usual fare too, and isn't
    a long itinerary (`slow`).

    Slow trips stay on the site, labeled. Oct 6-18, 27 of 63 emailed cards were slow
    (12 with ~10+ hours on the ground); the user doesn't want savings that cost a
    15-hour layover, and the 25% ranking discount never kept one out of the email.

    The usual-fare check (Oct 19): of 67 cards emailed Oct 6-19, 11 were under the bar
    at the usual fare, including 3 of the 5 that later fell below it (the other 2 can't
    be caught this way). No usual fare known (fewer than 3 real fares): today's fare decides.
    Dec 18: the usual fare must clear the bar by USUAL_FARE_MARGIN (was 1.00), today's by
    EMAIL_MARGIN 1.20 (was 1.10); see the constants.

    Nov 15 (user's call): a card valued on an estimated round trip (`rt_unavailable`,
    81% of the one-way fare) or with no tax figure at all (`taxes_unknown`) isn't
    emailed either; both stay on the site, labeled. Nov 11 JFK-CMN and Nov 12 EWR-DEL
    went out that way.
    """
    if d.get("slow") or d.get("rt_unavailable") or d.get("taxes_unknown"):
        return False
    bar = d.get("watch_bar", d["great_floor"])
    at_typical = d.get("cpp_at_typical")
    if at_typical is not None and at_typical < bar * USUAL_FARE_MARGIN:
        return False
    return d["cpp"] >= bar * EMAIL_MARGIN


STILL_AVAILABLE_MULTIPLE = 1.5  # a repeat must clear its bar by this much to be shown again
STILL_AVAILABLE_MAX = 3  # per email
STILL_AVAILABLE_GAP_DAYS = 7  # since it was last emailed or last shown here


def pick_still_available(pairs: list[tuple[str, dict]], routes: dict[str, dict],
                         shown: dict[str, str], now: datetime) -> list[dict]:
    """Deals emailed before, still listed today and exceptional: shown again in their
    own email section, never as new.

    Oct 23: 16 of 29 site cards were held back as repeats, 6 of them at 1.5x+ their bar.
    One email is easy to miss, and nothing in the inbox says a deal is still bookable.
    Each is shown at most once a week. The original email date in `routes` is left
    alone, so the repeat rule (ROUTE_MEMORY_DAYS) works as before.

    Only a card whose fare was fetched in this run qualifies: the section says
    "re-checked today", and 4 of 6 shown Nov 11-14 were on a fare borrowed from a
    nearby date days earlier (EWR-TLV Nov 14 on a Nov 8 fare). The week is counted in
    UTC dates: runs start 12-16 UTC, so 168 hours often meant 8 days.
    """
    best: dict[str, tuple[float, dict]] = {}
    today = now.astimezone(timezone.utc).date() if now.tzinfo else now.date()
    for _, d in pairs:
        if d.get("new") or not d.get("fare_this_run"):
            continue
        rk = route_report_key(d)
        prev = routes.get(rk)
        if prev is None or not worth_emailing(d):  # never sent, or held back for a reason
            continue
        ratio = d["cpp"] / d.get("watch_bar", d["great_floor"])
        if ratio < STILL_AVAILABLE_MULTIPLE:
            continue
        last = max(prev["at"], shown.get(rk, ""))
        if (today - _utc_date(last)).days < STILL_AVAILABLE_GAP_DAYS:
            continue
        if rk not in best or ratio > best[rk][0]:
            best[rk] = (ratio, d)
    return [d for _, d in sorted(best.values(), key=lambda t: -t[0])][:STILL_AVAILABLE_MAX]


def _utc_date(iso: str) -> date_cls:
    t = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return t.astimezone(timezone.utc).date() if t.tzinfo else t.date()


def route_report_key(d: dict) -> str:
    """One trip for email purposes: program, airports and cabin, whatever the date."""
    return "|".join([d["source"], d["origin"], d["dest"], d["cabin"]])


def seed_reported_routes(reported: dict[str, str]) -> dict[str, dict]:
    """Route history recovered from per-award keys ("[held:|watch:label|]source|origin|
    dest|cabin|points|date"), for digests written before reported_routes existed. They
    carry no CPP, so only a clear drop in points counts as materially better."""
    out: dict[str, dict] = {}
    for key, at in reported.items():
        parts = key.split(":", 1)[-1].split("|")
        if key.startswith("watch:"):
            parts = parts[1:]  # drop the watchlist label
        if len(parts) < 6:
            continue
        try:
            points = int(parts[4])
        except ValueError:
            continue
        rk = "|".join(parts[:4])
        prev = out.get(rk)
        out[rk] = {"at": max(at, prev["at"]) if prev else at, "cpp": float("inf"),
                   "points": min(points, prev["points"]) if prev else points}
    return out


def repeat_cpp(d: dict) -> float:
    """The value a repeat is judged on: CPP at the lower of today's fare and the route's
    usual fare (`cpp_at_typical`), or today's when the usual fare isn't known.

    User's call, Nov 15: a higher fare on another date isn't a better award. JFK-EZE
    Alaska business 60k went out at 3.52c Nov 6 and again at 4.25c Nov 9 on a pricier
    date, 3.19c at the usual fare. Replay Nov 8-14: 9 re-sends by today's fare, 7 at
    the usual fare (JFK-PLS Nov 8 and JFK-EZE Nov 9 held back).
    """
    at = d.get("cpp_at_typical")
    return d["cpp"] if at is None else min(d["cpp"], at)


def route_memory_entry(d: dict, at: str) -> dict:
    """What reported_routes remembers about an emailed trip."""
    return {"at": at, "cpp": d["cpp"], "points": d["points"], "cpp_at_usual": repeat_cpp(d)}


def materially_better(d: dict, prev: dict) -> bool:
    """Worth emailing again: clearly more value per point at the usual fare, or clearly
    fewer points. Entries saved before Nov 15 have no `cpp_at_usual`; their today's-fare
    CPP stands in."""
    return (repeat_cpp(d) >= prev.get("cpp_at_usual", prev.get("cpp", 0)) * REPEAT_BETTER_CPP
            or d["points"] <= prev.get("points", 0) * REPEAT_FEWER_POINTS)


def dedupe_sections(held: list[Scored], watch: list[dict], ranked: list[Scored]) -> list[Scored]:
    """One award, one card. Sections are grouped independently, so the same
    program/route/cabin surfaced twice in one email -- once under the watchlist
    and again under Top deals, on different dates and at different values, which
    reads as a contradiction. Keep the most useful placement: miles you already
    hold, then the watchlist the user asked for, then the general list.
    """
    best: dict[tuple, Scored] = {}
    for s in held + [s for g in watch for s, _ in g["deals"]] + ranked:
        k = _section_key(s)
        if k not in best or s.rank_value > best[k].rank_value:
            best[k] = s

    shown: set[int] = set()

    def keep(s: Scored) -> bool:
        """Keep the most valuable card for this program/route/cabin, once. The
        loser's date folds into the survivor's other_dates so the alternative
        isn't simply lost, and a deal that qualifies for two sections stays in
        the more useful one -- miles you hold, then your watchlist.
        """
        winner = best[_section_key(s)]
        if winner is s:
            if id(s) in shown:
                return False  # same award, already shown in an earlier section
            shown.add(id(s))
            return True
        if s.c.date != winner.c.date and s.c.date not in winner.other_dates:
            winner.other_dates.append(s.c.date)
            winner.other_dates.sort()
        return False

    held[:] = [s for s in held if keep(s)]
    for g in watch:
        g["deals"] = [(s, d) for s, d in g["deals"] if keep(s)]
    return [s for s in ranked if keep(s)]


def reconcile_fares(deals: list[Scored], log=print, reference: list[Scored] | None = None) -> int:
    """Value cards on the same route and cabin, on nearby dates, against the same fare.

    EWR-IST business published twice one day apart at $2,006 and $3,536: whichever
    card drew the higher fare looked like the better deal. Real fares do move day
    to day, but someone flexible enough to be offered eighteen dates would pay the
    lower one, so the lower fare is the honest comparison -- and using it removes
    the last place where fare noise, rather than the award, picks the winner.

    Only nearby dates are pooled: a February fare says nothing about an October one.
    `reference` awards add their own fares to the pool but are not revalued.
    """
    groups: dict[tuple, list[Scored]] = {}
    revalue = {id(s) for s in deals}
    members_in = {id(s): s for s in deals}
    members_in.update({id(s): s for s in reference or [] if id(s) not in members_in})
    for s in members_in.values():
        if s.one_way_cash is not None and s.cash is not None:
            # Confirmed nonstops are compared against <=1-stop fares and everything
            # else against any-stops fares, so pooling across the two would hand an
            # award a fare from the other pool under the wrong label. Unchecked and
            # connecting awards share the any-stops pool.
            groups.setdefault((s.c.origin, s.c.dest, price_cabin(s.c.cabin), _fare_pool(s)), []).append(s)
    changed = 0
    for members in groups.values():
        if len(members) < 2:
            continue
        members.sort(key=lambda s: s.c.date)
        cluster: list[Scored] = []
        for s in members + [None]:
            if cluster and (s is None or _days_between(cluster[0].c.date, s.c.date) > RECONCILE_WINDOW_DAYS):
                changed += _apply_cheapest_fare(cluster, revalue)
                cluster = []
            if s is not None:
                cluster.append(s)
    if changed:
        log(f"Fare reconciliation: {changed} deal(s) revalued at the cheapest fare found "
            f"on the same route and cabin within {RECONCILE_WINDOW_DAYS} days")
    return changed


def _fresh_cutoff() -> str:
    return (datetime.now(timezone.utc)
            - timedelta(days=FRESH_QUOTE_MAX_AGE_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fetched_this_run(s: Scored, cutoff: str | None = None) -> bool:
    """The award's own exact-date fare was fetched within FRESH_QUOTE_MAX_AGE_DAYS
    (quote timestamps share one fixed format, so they compare as strings)."""
    q = s.quote
    return bool(q is not None and not q.approx and q.price_usd is not None
                and (q.fetched_at or "") >= (cutoff or _fresh_cutoff()))


def reconcile_published(cards: list[Scored], scored: list[Scored], log=print) -> int:
    """Pool the cards about to be published, after fresh re-pricing, with this run's
    fares for nearby dates on the same route and cabin.

    Before Nov 15 this pooled the shortlist only, so a card whose cheaper neighbor
    wasn't shortlisted kept its own (higher) date's fare. Fares from earlier days are
    left out: fresh re-pricing exists to keep those off published cards.
    """
    ids, cutoff = {id(s) for s in cards}, _fresh_cutoff()
    return reconcile_fares(cards, log=log, reference=[
        s for s in scored if id(s) not in ids and _fetched_this_run(s, cutoff)])


def _days_between(a: str, b: str) -> int:
    return abs((datetime.strptime(b, "%Y-%m-%d") - datetime.strptime(a, "%Y-%m-%d")).days)


def _own_fare(s: Scored) -> float:
    """The date's own fare: pooling from an already-pooled figure would carry a fare
    across clusters (and, after re-pricing, from an earlier day's quote)."""
    return s.own_one_way if s.own_one_way is not None else s.one_way_cash


def _apply_cheapest_fare(cluster: list[Scored], revalue: set[int] | None = None) -> int:
    if len(cluster) < 2:
        return 0
    fares = sorted(_own_fare(s) for s in cluster)
    median = fares[len(fares) // 2]
    # One bad scrape shouldn't drag a whole route down: a fare far below the
    # cluster's median is treated as suspect rather than as the price to beat.
    credible = [f for f in fares if f >= median * RECONCILE_OUTLIER_FLOOR]
    low_ow = min(credible) if credible else fares[0]
    changed = 0
    for s in cluster:
        if revalue is not None and id(s) not in revalue:
            continue  # a reference fare only
        before = s.cash
        if s.one_way_cash <= low_ow:
            continue  # already at or under the cluster's floor: never raise a fare
        s.fare_reconciled = True
        s.pooled_nonstop = _fare_pool(s)
        # Only the one-way fare is pooled. A round-trip half belongs to its own
        # departure date and stay length (7/4/2 nights depending on how close the
        # return falls to the booking wall), so borrowing one would print a figure
        # from a different trip under this card's stay length.
        s.one_way_cash = low_ow
        _finalize_cash(s)
        if before is not None and s.cash is not None and before - s.cash > 1:
            changed += 1
    return changed


def verify_leaders(scored: list[Scored], candidates: list[Scored], rt_cache: dict | None,
                   trip_cache: dict | None, sources_reporting_seats: set[str],
                   round_trip: bool, bar_fn=None, max_passes: int = 3) -> list[Scored]:
    """Round-trip check + live re-verification, then regroup from the FULL scored
    list so a demoted leader doesn't take its whole destination down with it.

    Regrouping can promote a deal that was never checked, so this repeats until
    the leaders it returns have all been verified (or the pass limit is hit).
    """
    bar_fn = bar_fn or (lambda s: s.floor)
    limit = max(len(candidates), 1)
    pending = list(candidates)
    leaders: list[Scored] = []
    for _ in range(max_passes):
        if round_trip and rt_cache is not None:
            for s in pending:
                apply_round_trip(s, rt_cache)
        if trip_cache is not None:
            attach_trips(pending, trip_cache)
            for s in pending:
                if not still_bookable(s, sources_reporting_seats):
                    s.dropped = True
            if round_trip and rt_cache is not None:
                for s in pending:
                    if s.trip is not None and s.round_trip_half is not None:
                        apply_round_trip(s, rt_cache)  # cached offers: no new lookup
        kept = [s for s in scored if not s.dropped and s.cpp is not None and s.cpp >= bar_fn(s)]
        leaders = group_leaders(kept, bar_fn)
        pending = [s for s in leaders[:limit]
                   if (trip_cache is not None and s.trip is None and not s.trip_checked)
                   or (round_trip and rt_cache is not None and s.round_trip_half is None
                       and not s.rt_unavailable)]
        if not pending:
            break
    else:
        # Out of passes with leaders still unchecked. Regrouping promotes a new
        # leader every time one is demoted, so this can churn indefinitely; check
        # what is actually about to be published rather than shipping an award
        # nobody re-checked. No regroup afterwards: that is what churns.
        if trip_cache is not None:
            attach_trips(pending, trip_cache)
            for s in pending:
                if not still_bookable(s, sources_reporting_seats):
                    s.dropped = True
        if round_trip and rt_cache is not None:
            for s in pending:
                apply_round_trip(s, rt_cache)
        leaders = [s for s in leaders
                   if not s.dropped and s.cpp is not None and s.cpp >= bar_fn(s)]
    return leaders


def verify_selection(scored: list[Scored], select, rt_cache: dict | None, trip_cache: dict | None,
                    sources_reporting_seats: set[str], round_trip: bool, bar_fn=None,
                    max_rounds: int = 12, max_trip_lookups: int | None = None,
                    log=None) -> list[Scored]:
    """Verify what will actually be published, then backfill whatever drops out.

    The alternative -- verify a wide candidate set, then choose from it -- spends a
    call on every runner-up (~213 lookups to publish ~34 cards) and still leaves
    gaps, because each demoted leader promotes a fresh unchecked one and the pass
    limit cuts the churn off. Here the loop asks what would be published, checks
    exactly that, and repeats only for the ones that dropped, so it terminates when
    the published set is verified rather than when it runs out of passes.

    `select` takes the current leaders and returns the deals that would be published.
    """
    bar_fn = bar_fn or (lambda s: s.floor)
    use_rt = round_trip and rt_cache is not None
    held_back: dict[tuple, int] = {}  # last selection's awards held back by their route's round trips

    def current_selection():
        ratios = _route_rt_ratios(scored) if use_rt else {}
        above = [s for s in scored if not s.dropped and s.cpp is not None and s.cpp >= bar_fn(s)]
        kept = [s for s in above if _clears_bar_on_route_round_trips(s, ratios, bar_fn)]
        held_back.clear()
        kept_ids = {id(s) for s in kept}
        for s in above:
            if id(s) not in kept_ids:
                k = (s.c.origin, s.c.dest, s.c.cabin[:1], s.c.source)
                held_back[k] = held_back.get(k, 0) + 1
        return select(group_leaders(kept, bar_fn))

    selection: list[Scored] = current_selection()
    calls_before = _trip_calls(trip_cache) if trip_cache is not None else 0
    rounds_used = 0
    round_notes: list[str] = []  # logged only for a slow selection (see below)
    for round_no in range(max_rounds):
        rounds_used = round_no + 1
        # Stage 1, free: settle the round-trip checks before spending anything.
        # An award that hasn't had one is ranked on its one-way fare, which runs
        # well above half a round trip -- 61% of published cards are valued on the
        # round trip, median x0.84 of the one-way -- so every unchecked runner-up
        # is over-ranked and leapfrogs whatever was just checked. Letting that
        # settle on free Google lookups is what stops it churning through the
        # seats.aero quota.
        if round_trip and rt_cache is not None:
            for _ in range(max_rounds):
                pending_rt = [s for s in selection
                              if s.round_trip_half is None and not s.rt_unavailable]
                if not pending_rt:
                    break
                for s in pending_rt:
                    apply_round_trip(s, rt_cache)
                selection = current_selection()

        # Stage 2, paid: spend seats.aero only on the settled selection.
        # Biggest dollar claims first, so a budget that binds takes the headline last.
        pending = [s for s in sorted(selection, key=lambda s: -s.rank_value)
                   if trip_cache is not None and s.trip is None and not s.trip_checked]
        if not pending:
            break
        before = {id(s) for s in selection}
        valued = {id(s): (s.cpp, s.cash) for s in pending}
        attach_trips(pending, trip_cache, log=log, budget=max_trip_lookups)
        for s in pending:
            if not still_bookable(s, sources_reporting_seats):
                s.dropped = True
            elif round_trip and rt_cache is not None and s.trip is not None:
                apply_round_trip(s, rt_cache)  # cached offers: re-match now stops are known
        selection = current_selection()
        round_notes.append(_round_note(rounds_used, pending, selection, before, bar_fn, valued))
    else:
        # Out of rounds with some of the selection still unchecked (Sep 30: four
        # deals, including JFK-HND, were emailed without a live check or a round
        # trip). Check what is about to be published instead of shipping it
        # unchecked, and don't regroup afterwards: regrouping is what churns.
        unchecked = [s for s in selection if not s.dropped and trip_cache is not None
                     and s.trip is None and not s.trip_checked]
        if unchecked and log:
            log(f"::warning::Selection didn't settle in {max_rounds} rounds; checking the "
                f"{len(unchecked)} unchecked deal(s) it would publish")
        _verify(unchecked, rt_cache, trip_cache, sources_reporting_seats, round_trip, log=log)
        selection = [s for s in selection
                     if not s.dropped and s.cpp is not None and s.cpp >= bar_fn(s)]
    if log and round_notes and (rounds_used >= SLOW_SELECTION_ROUNDS or rounds_used == max_rounds):
        # Oct 23-25 used all 12 rounds and the totals alone couldn't say why.
        log("Selection rounds: " + " | ".join(round_notes))
    if log and held_back:
        # Nov 23: the first run with this rule published no held-miles deals; this is
        # how to tell whether the rule or the availability did that.
        top = sorted(held_back.items(), key=lambda kv: -kv[1])[:6]
        log(f"Held back {sum(held_back.values())} award(s) over the bar on their one-way fare but "
            "not at their route's round trips: "
            + ", ".join(f"{o}-{d} {c} {src} x{n}" for (o, d, c, src), n in top))
    if log and trip_cache is not None:
        log(f"Selection: {len(selection)} deal(s) settled in {rounds_used} round(s), "
            f"{_trip_calls(trip_cache) - calls_before} seats.aero lookup(s)")
    return [s for s in selection if not s.dropped]


SLOW_SELECTION_ROUNDS = 8  # Oct 6-22 settled in 5-11; log round detail from here


def _rt_route(s: Scored) -> tuple:
    return (s.c.origin, s.c.dest, price_cabin(s.c.cabin))


def _route_rt_ratios(scored: list[Scored]) -> dict[tuple, float]:
    """Per route and cabin: the median of value / one-way fare over this run's awards
    whose round trip has been looked at (priced, or estimated because none could be)."""
    by_route: dict[tuple, list[float]] = {}
    for s in scored:
        if (s.one_way_cash and s.cash is not None
                and (s.round_trip_half is not None or s.rt_unavailable)):
            by_route.setdefault(_rt_route(s), []).append(s.cash / s.one_way_cash)
    return {k: sorted(v)[len(v) // 2] for k, v in by_route.items()}


def _clears_bar_on_route_round_trips(s: Scored, ratios: dict[tuple, float], bar_fn) -> bool:
    """An award whose round trip hasn't been looked at yet still clears its bar when
    valued like the other dates on its route whose round trips have.

    Nov 19-22: JFK/EWR-KEF economy is $407 one-way on nearly every date but $190 as
    half a round trip. Each date was ranked on its one-way fare until its own round
    trip was priced, so selection priced and dropped one date per pass and spent a
    seats.aero lookup on whichever date was left when the passes ran out -- 12 rounds,
    and no held-miles deals at all on Nov 21-22. Fares move together across dates on
    one route; the award's own round trip still decides once it is priced.
    """
    if s.round_trip_half is not None or s.rt_unavailable or not s.one_way_cash or s.cash is None:
        return True
    ratio = ratios.get(_rt_route(s))
    if ratio is None or s.one_way_cash * ratio >= s.cash:
        return True
    cpp = valuation.compute_cpp(s.one_way_cash * ratio, s.taxes_usd, s.c.points)
    return cpp is not None and cpp >= bar_fn(s)


def _round_note(n: int, checked: list[Scored], selection: list[Scored], before: set[int],
                bar_fn, valued: dict | None = None) -> str:
    """One selection round in a line: each deal checked and what became of it
    (kept, gone, below bar, or replaced by another option), plus what moved in.

    "below bar" carries the value before and after the check: Nov 16's held-miles
    JFK/EWR-KEF JetBlue economy went below bar on 12 dates in a row and the log
    couldn't say whether the fare, the taxes or the stops had moved."""
    now = {id(s) for s in selection}
    valued = valued or {}

    def change(s: Scored) -> str:
        cpp0, cash0 = valued.get(id(s), (None, None))
        if cpp0 is None or s.cpp is None:
            return ""
        return (f" ({cpp0:.2f}→{s.cpp:.2f}¢ vs {bar_fn(s):.2f}"
                + (f", ${cash0:,.0f}→${s.cash:,.0f}" if cash0 and s.cash and cash0 != s.cash else "")
                + (f", {s.trip.stops} stop(s)" if s.trip is not None else "") + ")")

    def tag(s: Scored) -> str:
        return f"{s.c.origin}-{s.c.dest} {s.c.cabin[:1]} {s.c.source} {s.c.date}"

    def fate(s: Scored) -> str:
        if s.dropped:
            return "gone"
        if s.cpp is None or s.cpp < bar_fn(s):
            return "below bar" + change(s)
        if id(s) not in now:
            return "replaced" + (" (connects)" if s.connecting else "")
        return "kept"

    moved_in = [tag(s) for s in selection if id(s) not in before]
    return (f"r{n} checked {len(checked)}: " + ", ".join(f"{tag(s)} {fate(s)}" for s in checked)
            + (f"; in: {', '.join(moved_in)}" if moved_in else ""))


def _verify(deals, rt_cache, trip_cache, sources_reporting_seats, round_trip, log=None) -> None:
    if round_trip and rt_cache is not None:
        for s in deals:
            apply_round_trip(s, rt_cache)
    if trip_cache is not None:
        attach_trips(deals, trip_cache, log=log)
        for s in deals:
            if not still_bookable(s, sources_reporting_seats):
                s.dropped = True
            elif round_trip and rt_cache is not None and s.trip is not None:
                apply_round_trip(s, rt_cache)  # cached offers: re-match now stops are known


SELECT_THEN_VERIFY = True  # False restores the verify-a-wide-candidate-set order


def shortlist(scored: list[Scored], top: int, min_economy: int = 5, rt_cache: dict | None = None,
              round_trip: bool = False, trip_cache: dict | None = None,
              sources_reporting_seats: set[str] | None = None,
              max_trip_lookups: int | None = None, log=None) -> list[Scored]:
    leaders = group_leaders(scored)
    if round_trip or trip_cache is not None:
        if SELECT_THEN_VERIFY:
            return verify_selection(scored, lambda ls: pick_top(ls, top, min_economy), rt_cache,
                                    trip_cache, sources_reporting_seats or set(), round_trip,
                                    max_trip_lookups=max_trip_lookups, log=log)
        else:
            premium = [s for s in leaders if s.c.cabin in ("BUSINESS", "FIRST")][: top + ROUND_TRIP_CHECK_EXTRA]
            economy = [s for s in leaders if s.c.cabin not in ("BUSINESS", "FIRST")][: max(min_economy + 5, top)]
            leaders = verify_leaders(scored, premium + economy, rt_cache, trip_cache,
                                     sources_reporting_seats or set(), round_trip)
    return pick_top(leaders, top, min_economy)


def held_miles_report(scored: list[Scored], rt_cache: dict, round_trip: bool = True,
                      trip_cache: dict | None = None,
                      sources_reporting_seats: set[str] | None = None, log=None) -> list[Scored]:
    """Best deals bookable outright with miles already sitting in a program."""
    mine = [s for s in scored if s.bookable_now]
    if SELECT_THEN_VERIFY:
        return verify_selection(
            mine, lambda ls: sorted(ls, key=lambda s: -s.rank_value)[:HELD_MILES_DEALS],
            rt_cache, trip_cache, sources_reporting_seats or set(), round_trip,
            log=(lambda m: log(f"[held miles] {m}")) if log else None)
    else:
        leaders = verify_leaders(mine, group_leaders(mine)[: HELD_MILES_DEALS + 4], rt_cache, trip_cache,
                                 sources_reporting_seats or set(), round_trip)
    return sorted(leaders, key=lambda s: -s.rank_value)[:HELD_MILES_DEALS]


def watch_report(scored: list[Scored], watchlist: list[WatchEntry], rt_cache: dict,
                 round_trip: bool = True, trip_cache: dict | None = None,
                 sources_reporting_seats: set[str] | None = None, log=None) -> list[dict]:
    out = []
    for w in watchlist:
        mine = [s for s in scored if any(x is w for x in s.watch)]

        def bar(s, w=w):
            return w.bar_for(s.c.cabin, s.c.program)

        def _watch_pick(ls, bar=bar):
            ls = sorted(ls, key=lambda s: -(s.rank_surplus_vs(bar(s))
                                            * (s.rank_value / s.rank_surplus if s.rank_surplus else 1)))
            return ls[:WATCH_DEALS_PER_ENTRY]

        if SELECT_THEN_VERIFY:
            leaders = verify_selection(mine, _watch_pick, rt_cache, trip_cache,
                                       sources_reporting_seats or set(), round_trip, bar,
                                       log=(lambda m, w=w: log(f"[{w.label}] {m}")) if log else None)
        else:
            leaders = verify_leaders(mine, group_leaders(mine, bar)[: WATCH_DEALS_PER_ENTRY + 4], rt_cache,
                                     trip_cache, sources_reporting_seats or set(), round_trip, bar)
            leaders.sort(key=lambda s: -(s.rank_surplus_vs(bar(s))
                                         * (s.rank_value / s.rank_surplus if s.rank_surplus else 1)))
        deals = []
        for s in leaders[:WATCH_DEALS_PER_ENTRY]:
            d = s.to_dict()
            d["watch_bar"] = bar(s)
            d["watch_surplus_usd"] = round(s.surplus_vs(bar(s)))
            deals.append((s, d))
        out.append({"label": w.label, "matched_awards": len(mine), "bar_fn": bar,
                    "priced": sum(1 for s in mine if s.cpp is not None), "deals": deals})
    return out


# ── reporting ────────────────────────────────────────────────────────────────
def _write_json_atomic(path: str, data: dict) -> None:
    """A crash mid-write would leave unparseable JSON, losing the report history
    and re-emailing everything next run."""
    import tempfile
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".digest-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=1)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _load_digest() -> dict:
    try:
        with open(DIGEST_PATH) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def run(max_lookups: int, top: int, send_email: bool, include_planned: bool = False,
        round_trip: bool = True, log=print, max_watch_lookups: int = DEFAULT_MAX_WATCH_LOOKUPS,
        resend: bool = False, use_watchlist: bool = True) -> dict:
    flight_search.reset_backoff(enabled=True)
    ROUTE_NONSTOP_SEEN.clear()
    CARD_CHECKS.clear()
    started = datetime.now(timezone.utc)
    config = award_scanner.load_config()
    watchlist = load_watchlist(config) if use_watchlist else []
    if watchlist:
        extra = sorted({d for w in watchlist for d in w.dests} - set(config["destinations"]))
        cabins = list(dict.fromkeys(config["cabins"] + [c for w in watchlist for c in (w.cabins or [])]))
        config = {**config, "destinations": config["destinations"] + extra, "cabins": cabins}
    digest_before = _load_digest()
    program_balances = ledger.load_program_balances()
    transferable = award_scanner.transferable_sources(include_planned)
    held_sources = award_scanner.sources_for_programs(program_balances)
    left = award_scanner.remaining_calls()
    if left is not None and left < 250:
        log(f"::warning::Only {left} seats.aero calls left today (a full scan needs ~240). "
            "The scan will cover what it can and stop.")
    cands, scan_stats = award_scanner.scan(config, include_planned=include_planned, extra_sources=held_sources)
    if not cands:
        log("::error::No awards scanned (seats.aero quota exhausted or the API is down); "
            "keeping the previous digest.")
        stale = _load_digest() or {"top": [], "held_miles": [], "watchlist": []}
        stale["scan_failed"] = True
        return stale
    log(f"Scan: {scan_stats['candidates']:,} fresh awards from {scan_stats['calls']} seats.aero calls "
        f"({scan_stats['stale']:,} stale rows dropped; {scan_stats['rate_limit_remaining']} calls left today)")
    if scan_stats.get("quota_exhausted"):
        log("::warning::seats.aero's daily call quota ran out mid-scan; this digest covers only the "
            f"programs scanned so far ({', '.join(scan_stats['sources'][:6])}...). It resets 24h after "
            "the first call of the day.")
    if scan_stats.get("truncated"):
        log(f"WARNING: results cut off at the page limit for {', '.join(scan_stats['truncated'])}")
    if scan_stats.get("aborted"):
        log(f"::warning::seats.aero kept timing out or erroring, so the scan stopped early after "
            f"{len(scan_stats['failed'])} failed program/cabin slices; this digest covers only what "
            "was scanned before that.")
    elif scan_stats.get("failed"):
        log(f"::warning::seats.aero failed for {', '.join(scan_stats['failed'])} even after retries; "
            "those programs/cabins are missing from today's digest.")

    history = award_history.record(cands)
    hist_series = award_history.series(history)
    log(f"Award history: {len(history)} day(s) kept, {len(history.get(max(history), {})):,} price "
        f"changes today, {sum(1 for v in hist_series.values() if len(v) >= award_history.MIN_DAYS_FOR_PERCENTILE):,} "
        "route/cabin/months with enough history to rank on")
    _warn_on_source_drop(scan_stats, digest_before, log)
    training_rows = fare_model.training_rows()
    _warn_on_stale_training(training_rows, log)
    model = fare_model.FareModel(training_rows)
    log(f"Fare model: {model.summary()}")
    if program_balances:
        unscannable = sorted(set(program_balances) - set(award_scanner._PARTNER_TO_SOURCE))
        log(f"Miles already held in: {', '.join(sorted(program_balances)) or 'no programs'}"
            + (f" (not covered by seats.aero: {', '.join(unscannable)})" if unscannable else ""))
    # Programs that never report seat counts (American always says 0) must not be
    # treated as sold out; only trust a 0 from a program that reports seats elsewhere.
    sources_reporting_seats = {c.source for c in cands if c.seats > 0}
    # Each scan sees tens of thousands of awards, so what this account actually
    # encounters keeps the tax table current as surcharges change.
    try:
        award_taxes.save(award_taxes.learn(cands, award_taxes.load(strict=True)))
    except (OSError, award_taxes.Unreadable) as e:
        # Never write a fresh table over one we couldn't read: that would delete the
        # curated figures and send every zero-tax program back to $0.
        log(f"::warning::Couldn't update the award tax table ({e}); leaving it untouched.")
    scored = score_candidates(cands, model, watchlist, program_balances)
    # Programs scanned only because you hold miles there (e.g. American, Delta) can't be
    # topped up from your cards, so keep those awards only when your miles fully cover them.
    scored = [s for s in scored if s.c.source in transferable or s.bookable_now]
    promising = sum(1 for s in scored if s.p_great >= MIN_P_GREAT_TO_PRICE)
    log(f"Estimates: {len(scored):,} awards worth considering, {promising:,} with a "
        f">= {MIN_P_GREAT_TO_PRICE:.0%} chance of clearing their bar; "
        f"{sum(1 for s in scored if s.watch):,} match the watchlist")

    del cands  # the scan's raw rows aren't needed once scored
    price_stats = price_promising(scored, max_lookups, log=log, max_watch_lookups=max_watch_lookups,
                                  watchlist=watchlist)
    # Before anything is chosen. group_leaders picks one date per destination by
    # surplus, so whichever date drew the highest fare wins the group and the losing
    # dates are discarded as "other dates" -- reconciling afterwards could correct
    # the number on the card but never the choice of card. Uses fares already
    # fetched, so it costs no lookups.
    pre_reconciled = reconcile_fares([s for s in scored if s.cash is not None], log=log)
    reuse = reuse_holdout(scored, HOLDOUT_LOOKUPS, log=log)
    drift = estimate_drift(price_stats.pop("estimate_errors", []))
    _warn_on_health(price_stats, scan_stats, max_lookups, log)
    log(f"Pricing: {price_stats}")
    if drift:
        log(f"Fare estimates vs fresh fares: {drift['median_pct']}% median error, "
            f"{drift['p90_pct']}% at the 90th percentile ({drift['n']} lookups)")
        if drift["median_pct"] > ESTIMATE_DRIFT_WARN_PCT:
            log(f"::warning::Fare estimates are drifting ({drift['median_pct']}% median error, "
                f"expected under {ESTIMATE_DRIFT_WARN_PCT}%): the deals picked for pricing may be "
                "poorly chosen. Check fare_model against recent cash_quotes.")

    digest = _load_digest()
    cutoff = (started - timedelta(days=REPORT_COOLDOWN_DAYS)).isoformat()
    reported = {k: v for k, v in digest.get("reported", {}).items() if v >= cutoff}
    # --resend emails everything currently listed, but must not erase the history:
    # a wiped history would re-email every deal again on the next normal run.
    already = {} if resend else reported
    # The same trip on another date or at a few hundred points' difference: Sep 27 -
    # Oct 4, 74 of 152 emailed cards repeated a route/program/cabin already emailed
    # (JFK-ANU on American went out on 5 different days). report_key includes the date
    # and points, so every new date counted as a new deal.
    reported_routes = seed_reported_routes(reported)
    route_cutoff = (started - timedelta(days=ROUTE_MEMORY_DAYS)).isoformat()
    reported_routes.update({k: v for k, v in digest.get("reported_routes", {}).items()
                            if v.get("at", "") >= route_cutoff})
    already_routes = {} if resend else reported_routes

    def is_new(key: str, d: dict) -> bool:
        if key in already:
            return False
        if not worth_emailing(d):
            return False
        prev = already_routes.get(route_report_key(d))
        return prev is None or materially_better(d, prev)

    # BEFORE selection. rank_value reads history_pct, so setting it afterwards left
    # it None through every selection round: the nudge only reordered a set already
    # chosen without it, and never influenced which awards got a lookup.
    for s in scored:  # how unusual is this price for this route/cabin/month?
        s.history_pct, s.history_days = award_history.percentile(
            hist_series, award_history.key_for(s.c.source, s.c.origin, s.c.dest, s.c.cabin, s.c.date),
            s.c.points)

    rt_cache: dict = {}
    trip_cache: dict = {}
    ranked = shortlist(scored, top, rt_cache=rt_cache, round_trip=round_trip, trip_cache=trip_cache,
                       sources_reporting_seats=sources_reporting_seats, log=log)
    held = held_miles_report(scored, rt_cache, round_trip=round_trip, trip_cache=trip_cache,
                             sources_reporting_seats=sources_reporting_seats, log=log)
    watch = watch_report(scored, watchlist, rt_cache, round_trip=round_trip, trip_cache=trip_cache,
                         sources_reporting_seats=sources_reporting_seats, log=log)

    if round_trip:
        about_to_publish = {id(s): s for s in ranked + held}
        about_to_publish.update({id(s): s for g in watch for s, _ in g["deals"]})
        retry_round_trips(list(about_to_publish.values()), rt_cache, log=log)

    if FRESH_PRICE_SHORTLIST:
        shortlisted = {id(s): s for s in ranked + held}
        shortlisted.update({id(s): s for g in watch for s, _ in g["deals"]})
        reprice_stats = reprice_fresh(list(shortlisted.values()), log=log)
        # Again after fresh re-pricing, which moves fares on the shortlist only, and
        # now keyed on the stop counts the flight checks found.
        pre_reconciled += reconcile_published(list(shortlisted.values()), scored, log=log)
        # Re-pricing and reconciliation can push a deal below its bar: rebuild the
        # lists rather than publishing a deal that no longer qualifies.
        ranked = pick_top([s for s in ranked if s.cpp is not None and s.cpp >= s.floor], top)
        held = sorted([s for s in held if s.cpp is not None and s.cpp >= s.floor],
                      key=lambda s: -s.rank_value)
        for g in watch:
            g["deals"] = [(s, s.to_dict()) for s, _ in g["deals"]
                          if s.cpp is not None and s.cpp >= g["bar_fn"](s)]
            for s, d in g["deals"]:
                d["watch_bar"] = g["bar_fn"](s)
                d["watch_surplus_usd"] = round(s.surplus_vs(g["bar_fn"](s)))
    else:
        reprice_stats = {}

    # After re-pricing: that is what moves the leader's fare and can make the program
    # chosen during selection the wrong one. Held-miles deals stay put -- the point of
    # that section is that no transfer is needed.
    # Swapped-in cards get the same fresh fare and pooling the shortlist just had.
    alt_stats: dict = {}
    swaps = promote_better_alternatives(ranked, scored, rt_cache, trip_cache, sources_reporting_seats,
                                        round_trip, log=log, fresh=FRESH_PRICE_SHORTLIST,
                                        stats=alt_stats)
    ranked = sorted((swaps.get(id(s), s) for s in ranked), key=lambda s: -s.rank_value)
    for g in watch:
        g_swaps = promote_better_alternatives([s for s, _ in g["deals"]], scored, rt_cache, trip_cache,
                                              sources_reporting_seats, round_trip,
                                              bar_fn=g["bar_fn"],
                                              log=lambda m, g=g: log(f"[{g['label']}] {m}"),
                                              fresh=FRESH_PRICE_SHORTLIST, stats=alt_stats)
        g["deals"] = [(g_swaps[id(s)], None) if id(s) in g_swaps else (s, d) for s, d in g["deals"]]

    ranked = dedupe_sections(held, watch, ranked)

    # NB: not `reported` -- that name holds the 14-day email history and is written
    # to the digest; clobbering it broke the digest write.
    reported_deals = ranked + held + [s for g in watch for s, _ in g["deals"]]
    return_cands, returns_covered = ((scan_return_legs(reported_deals, config, log=log))
                                     if round_trip else ([], False))
    with_returns = attach_return_options(reported_deals, scored, return_cands)
    log(f"Return legs found for {with_returns} of {len(reported_deals)} reported deals")
    for s in reported_deals:
        # Only claim there's no return award where the scan actually covered that
        # route: a partial scan otherwise turns "we didn't look" into "there isn't one".
        s.returns_checked = returns_covered

    # Serialize now: watch_report regroups some of the same objects and rewrites
    # their other_dates/alternatives for its own subset.
    top_pairs = []
    for s in ranked:
        d = s.to_dict()
        d["new"] = is_new(s.report_key, d)
        top_pairs.append((s.report_key, d))
    held_pairs = []
    for s in held:
        d = s.to_dict()
        key = f"held:{s.report_key}"
        d["new"] = is_new(key, d)
        held_pairs.append((key, d))
    log(f"Round-trip checks: {len(rt_cache)} ({sum(1 for v in rt_cache.values() if v)} priced); "
        f"flight details: {_trip_calls(trip_cache)} checked, "
        f"{sum(1 for v in trip_cache.values() if v is None)} gone/repriced, "
        f"{sum(1 for v in trip_cache.values() if isinstance(v, award_trips.TripInfo) and v.mixed_cabin)}"
        " mixed cabin")
    _log_google_lookups(log)
    watch_out, watch_pairs = [], []
    for g in watch:
        rebuilt = []
        for s, _ in g["deals"]:
            # Re-serialize: these dicts were built before attach_return_options ran,
            # so a watchlist card would say "no matching return award" even when one
            # had just been paired to it.
            d = s.to_dict()
            d["watch_bar"] = g["bar_fn"](s)
            d["watch_surplus_usd"] = round(s.surplus_vs(g["bar_fn"](s)))
            key = f"watch:{g['label']}|{s.report_key}"
            d["watch_label"], d["new"] = g["label"], is_new(key, d)
            rebuilt.append((s, d))
            watch_pairs.append((key, d))
        g["deals"] = rebuilt
        watch_out.append({"label": g["label"], "matched_awards": g["matched_awards"],
                          "priced": g["priced"], "deals": [d for _, d in g["deals"]]})

    balances = ledger.load_balances()
    for _, d in top_pairs + held_pairs + watch_pairs:
        d["pay_summary"] = funding.plan(d["program"], d["points"], balances, program_balances).summary
    fresh_watch = sorted([(k, d) for k, d in watch_pairs if d["new"]], key=lambda kd: -kd[1]["watch_surplus_usd"])
    fresh = ([(k, d) for k, d in held_pairs if d["new"]] + fresh_watch[:WATCH_EMAIL_MAX]
             + [(k, d) for k, d in top_pairs if d["new"]])
    shown_before = {k: v for k, v in digest.get("still_available_shown", {}).items() if v >= cutoff}
    still_available = pick_still_available(top_pairs + held_pairs + watch_pairs, already_routes,
                                           shown_before, started)
    emailed = 0
    out_email_failed: list[str] = []
    # Which cards the user actually received. `new` only says a card qualified: a
    # watchlist card past WATCH_EMAIL_MAX or a failed send never arrives, and Still
    # available cards aren't new. Set to True below once the send succeeds.
    for _, d in top_pairs + held_pairs + watch_pairs:
        d["emailed"] = False
    if send_email and fresh and not deal_email.is_configured():
        log("::warning::Gmail isn't configured (GMAIL_ADDRESS / GMAIL_APP_PASSWORD): no digest email sent.")
    if send_email and fresh and deal_email.is_configured():
        held_new = [d for k, d in fresh if k.startswith("held:")]
        watch_new = [d for k, d in fresh if k.startswith("watch:")]
        top_new = [d for k, d in fresh if not k.startswith(("held:", "watch:"))]
        # dedupe_sections already left one card per program/route/cabin; this is a
        # safety net for the count in the subject line.
        n_unique = len({k.split(":", 1)[-1].split("|", 1)[-1] if k.startswith("watch:")
                        else k.split(":", 1)[-1] for k, _ in fresh})
        # Biggest by RANKED value, not raw surplus: the subject line shouldn't headline
        # a deal that only looks big because today's fare is spiking.
        lead = max((d for _, d in fresh), key=lambda d: d.get("ranked_value_usd") or 0)
        outage = " ".join(n for n in (throttle_note(google_coverage(price_stats, rt_cache)),
                                      rt_outage_note([d for _, d in fresh])) if n) or None
        bonus_note = funding.bonus_list_health()
        if bonus_note:
            log(f"::warning::{bonus_note}")
        import places
        try:
            deal_email.send_digest_email(
                [("✅ Book now with miles you already have",
                  "Covered by miles already in your airline accounts: no transfer needed.", held_new),
                 ("⭐ Your watchlist", "Destinations you asked to watch, in their best seasons.", watch_new),
                 ("🏆 Best in economy and premium economy",
                  "Cabins you'd realistically buy, so the dollars saved are dollars you'd "
                  "otherwise have spent.", [d for d in top_new if not is_premium(d)]),
                 ("🥂 Best in business and first",
                  "Bigger numbers, but measured against fares that run several times the "
                  "economy price — worth it if you'd fly up front, not cash you'd have spent.",
                  [d for d in top_new if is_premium(d)]),
                 ("🔁 Still available from earlier emails",
                  "Not new: sent at least a week ago, still bookable, and re-priced today at "
                  f"{STILL_AVAILABLE_MULTIPLE:g}x its bar or better. Each is shown here at most "
                  "once a week.", still_available)],
                subject=(f"✈️ {n_unique} new award deal{'s' if n_unique != 1 else ''}: "
                         f"{places.city(lead['dest'])} {'~' if lead.get('rt_unavailable') else ''}"
                         f"{lead['cpp']:.1f}¢/pt"
                         + (f", {len(held_new)} bookable with miles you have" if held_new else "")),
                warning=outage,
                intro=(f"Picked from {scan_stats['candidates']:,} award seats on seats.aero. Deals are "
                       "valued at the lower of the one-way fare and half a round trip, and re-priced "
                       "today against Google Flights where a fare was available for the exact date -- "
                       "cards that say so used a nearby date instead. Awards the estimate rated "
                       "unpromising were never priced, so a bargain can still be missed."
                       + (f" {bonus_note}" if bonus_note else "")),
            )
            emailed = n_unique
            for k, d in fresh:
                d["emailed"] = True
                reported.setdefault(k, started.isoformat())
                reported_routes[route_report_key(d)] = route_memory_entry(d, started.isoformat())
            for d in still_available:
                d["reminded"] = d["emailed"] = True
                shown_before[route_report_key(d)] = started.isoformat()
        except Exception as e:
            log(f"::error::Deal Finder could not send the digest email: {type(e).__name__}: {e}")
            out_email_failed.append(str(e))

    public = {"pay_summary", "held_miles", "top_up_needed", "bookable_now"}  # keep balances private
    out = {
        "generated_at": started.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "scan": scan_stats,
        "model": model.summary(),
        "pricing": price_stats,
        "repricing": ({**reprice_stats, "alternatives": alt_stats} if any(alt_stats.values())
                      else reprice_stats),
        "estimate_drift": drift,
        "reuse_error": reuse,
        "round_trip_checks": len(rt_cache),
        "google_coverage": google_coverage(price_stats, rt_cache),
        # Read by tools/already_ran.py: the Mac redoes a digest throttled in the cloud.
        "throttled": throttle_note(google_coverage(price_stats, rt_cache)) is not None,
        "runner": os.environ.get("RUNNER_ENVIRONMENT") or "local",
        # How much seats.aero re-verification actually cost, and what it caught.
        # Without this the digest can't answer "were the published deals checked,
        # and what did it take?" -- which is the whole point of the section.
        "verification": {
            "trip_lookups": _trip_calls(trip_cache),
            "gone_or_repriced": sum(1 for k, v in trip_cache.items() if k != "__stop__" and v is None),
            "lookup_failed": sum(1 for k, v in trip_cache.items() if k != "__stop__" and v == "failed"),
            "budget": MAX_TRIP_LOOKUPS,
            "fares_reconciled": pre_reconciled,
            "hit_budget": bool(trip_cache.get("__stop__")),
        },
        "held_miles": [{k: v for k, v in d.items() if k not in public} for _, d in held_pairs],
        "watchlist": [{**g, "deals": [{k: v for k, v in d.items() if k not in public} for d in g["deals"]]}
                      for g in watch_out],
        "top": [{k: v for k, v in d.items() if k not in public} for _, d in top_pairs],
        "emailed_new": emailed, "email_failed": out_email_failed,
        "reported": reported,
        "reported_routes": reported_routes,
        "still_available_shown": shown_before,
    }
    # The site recomputes "how to pay" locally from your balances, so the public
    # digest never carries them.
    _write_json_atomic(DIGEST_PATH, out)
    return out


def preview_sources(sources: list[str], max_lookups: int = 60, top: int = 10, log=print) -> dict:
    """Best deals in specific programs you can't reach today (e.g. what a new card would
    unlock), on your usual routes. No watchlist, no digest, no email."""
    config = {**award_scanner.load_config(), "sources": sources}
    if not sources:
        return {"deals": [], "candidates": 0, "calls": 0}
    cands, stats = award_scanner.scan(config, extra_sources=sources)
    log(f"Found {stats['candidates']:,} awards in {', '.join(sources)} ({stats['calls']} seats.aero calls). Pricing…")
    scored = [s for s in score_candidates(cands, fare_model.FareModel()) if s.c.source in sources]
    price_promising(scored, max_lookups, log=log)
    # A fresh cache would let one click spend the whole MAX_TRIP_LOOKUPS budget on
    # top of its own scan, starving the scheduled run that the digest depends on.
    trip_cache: dict = {}
    ranked = shortlist(scored, top, rt_cache={}, round_trip=True, trip_cache=trip_cache,
                       max_trip_lookups=INTERACTIVE_TRIP_LOOKUPS)
    return {"deals": [s.to_dict() for s in ranked], "candidates": stats["candidates"],
            "calls": stats["calls"] + _trip_calls(trip_cache)}


def _line(i: int, d: dict) -> str:
    more = f" +{len(d['other_dates'])}d" if d["other_dates"] else ""
    rt = "RT" if d.get("round_trip_half") is not None and d["cash_price"] == d["round_trip_half"] else "  "
    return (f"{i:>2}. {d['origin']}-{d['dest']} {d['cabin'][:4]} {d['program'][:24]:24} {d['date']}{more:6} "
            f"{d['points']:>7,} + ${d['taxes_usd']:.0f} vs ${d['cash_price']:,.0f} {rt} {d['cpp']:.2f}¢ "
            f"+${d.get('watch_surplus_usd', d['surplus_usd']):,.0f}{'  NEW' if d['new'] else ''}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--max-lookups", type=int, default=DEFAULT_MAX_LOOKUPS)
    ap.add_argument("--top", type=int, default=DEFAULT_TOP)
    ap.add_argument("--max-watch-lookups", type=int, default=DEFAULT_MAX_WATCH_LOOKUPS)
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--resend", action="store_true",
                    help="email every current deal, ignoring the 60-day route memory and the 14-day "
                         "per-award cooldown (for testing); the history is kept")
    ap.add_argument("--no-round-trip", action="store_true", help="skip the round-trip fare check")
    ap.add_argument("--include-planned", action="store_true",
                    help="also scan programs reachable only from cards you plan to get")
    args = ap.parse_args(argv)
    try:
        out = run(args.max_lookups, args.top, not args.no_email, args.include_planned, not args.no_round_trip,
                  max_watch_lookups=args.max_watch_lookups, resend=args.resend)
    except (seats_aero.SearchFailed, seats_aero.NotConfigured) as e:
        print(f"::error::seats.aero is unavailable: {e}")
        return 1
    if out.get("scan_failed"):
        print("::error::The scan returned no awards, so this digest is yesterday's. "
              "Check the seats.aero quota and key.")
        return 1  # a silent green run looks exactly like "nothing new today"
    if out.get("email_failed"):
        return 1  # fail the scheduled run so GitHub tells you the email didn't go out
    if out["held_miles"]:
        print("\n✅ Book now with miles you already hold:")
        for i, d in enumerate(out["held_miles"], 1):
            print(_line(i, d))
    for g in out["watchlist"]:
        print(f"\n⭐ {g['label']}: {len(g['deals'])} deal(s) from {g['matched_awards']:,} matching awards "
              f"({g['priced']} priced)")
        for i, d in enumerate(g["deals"], 1):
            print(_line(i, d))
    print(f"\nTop {len(out['top'])} (RT = valued at half a round trip):")
    for i, d in enumerate(out["top"], 1):
        print(_line(i, d))
    return 0


if __name__ == "__main__":
    sys.exit(main())
