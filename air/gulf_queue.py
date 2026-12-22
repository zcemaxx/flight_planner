"""Uncalibrated arrival queues for DXB, DOH and AUH using the local weekly snapshot."""
from dataclasses import dataclass
import csv
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from math import ceil
from pathlib import Path
from threading import Lock

from air import auh_mix
from air.arrival_check import (DAYS, SLOT_MIN, QueueUnavailable, profile_period,
                               service_minutes, simulate_week)


@dataclass(frozen=True)
class Hall:
    desks: int
    gates: int
    walk_min: int
    gate_seconds: int


# Arrival equipment scenarios. DOH uses half the reported bidirectional total.
# The AUH arrival-only allocation is unverified.
HALLS = {
    "DXB": {"T1": Hall(45, 20, 15, 20), "T2": Hall(38, 10, 10, 20), "T3": Hall(72, 40, 20, 20)},
    "DOH": {"Main": Hall(44, 38, 15, 20)},
    "AUH": {"A": Hall(38, 34, 15, 20)},
}
DESK_SECONDS = 90
DESK_SHARE = 0.50   # Scenario only. No measured channel split or eligibility inference.
TAXI_MIN = DEPLANE_MIN = 10
TIERS = (("quiet", .40, .75), ("normal", .60, .85), ("busy", .80, .95), ("peak", .95, 1.00))
SLOTS_HOUR = 60 // SLOT_MIN
SLOTS_WEEK = 7 * 24 * SLOTS_HOUR
_profile_lock = Lock()


@lru_cache(maxsize=1)
def _auh_events():
    """Use the dated local copy only when it reproduces this week's AUH totals."""
    from air import opensky_profile as op
    path = Path(__file__).with_name("auh_landing_events.csv")
    if not path.exists() or list(profile_period() or []) != ["2026-12-11", "2026-12-17"]:
        return ()
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    expected = {r.callsign: int(r.landings) for r in op.read_table(op.HUB_ARRIVALS_CSV).itertuples()
                if r.hub_icao == "OMAA"}
    if Counter(r["profile_callsign"] for r in rows) != expected:
        return ()
    if len({r["fr24_id"] for r in rows}) != len(rows):
        raise QueueUnavailable("Duplicate AUH events")
    events = []
    for r in rows:
        t = datetime.fromisoformat(r["arrival_utc"].replace("Z", "+00:00"))
        local = t.astimezone(timezone(timedelta(hours=4)))
        if r["destination_icao"] != "OMAA" or not date(2026,12,11) <= local.date() <= date(2026,12,17):
            raise QueueUnavailable("AUH event outside sample")
        if op.AIRPORT_COUNTRY.get(r["origin_icao"]) != "AE":
            origin = {"HESG": "HEMK"}.get(r["origin_icao"], r["origin_icao"])
            events.append((local, r["operating_airline"], r["typecode"],
                           r["profile_flight"], origin, r["profile_callsign"]))
    return tuple(events)


def _event_slots(events, by_airline, by_type, lag):
    from air import opensky_profile as op
    slots = [0.0] * SLOTS_WEEK
    for t, airline, aircraft, *_ in events:
        minute = t.weekday() * 1440 + 60 * t.hour + t.minute + lag
        seats = by_airline.get((airline, aircraft), by_type.get(aircraft, op.DEFAULT_SEATS))
        slots[(minute // SLOT_MIN) % SLOTS_WEEK] += seats * op.LOAD_FACTOR
    return slots


@lru_cache(maxsize=1)
def _auh_arrivals():
    """Dated events when present, otherwise reconstruct the weekly service observations."""
    from air import opensky_profile as op
    by_airline = op.make_airline_seat_lookup()
    by_type = op.make_aircraft_seat_lookup()

    def pax(airline, aircraft):
        return by_airline.get((airline, aircraft), by_type.get(aircraft, op.DEFAULT_SEATS)) * op.LOAD_FACTOR

    events = _auh_events()
    if events:
        return tuple(auh_mix.Arrival(t.weekday()*1440 + t.hour*60 + t.minute, flight, origin,
                                     cs, pax(airline, aircraft))
                     for t, airline, aircraft, flight, origin, cs in events)
    routes = {r.callsign: r for r in op.read_table(op.LONG_HAUL_CSV).itertuples()
              if r.destination_icao == "OMAA"}
    arrivals = []
    for row in op.read_table(op.HUB_ARRIVALS_CSV).itertuples():
        if row.hub_icao != "OMAA":
            continue
        route = routes.get(row.callsign)
        aircraft = route.typecode if route else ""
        origin = row.origin_icao or (route.origin_icao if route else "")
        if op.AIRPORT_COUNTRY.get(origin) == "AE" or not op.is_passenger_flight(row.callsign, aircraft):
            continue
        days = row.days_seen.split()
        h, m = map(int, row.typical_arrival_local.split(":"))
        if not days or not 0 <= h < 24 or not 0 <= m < 60 or int(row.landings) < len(days):
            raise QueueUnavailable("Invalid AUH arrival sample")
        airline = route.airline_icao if route else row.callsign[:3]
        volume = pax(airline, aircraft) * int(row.landings) / len(days)
        for day in days:
            arrivals.append(auh_mix.Arrival(DAYS.index(day)*1440 + h*60 + m,
                                            route.flight_number if route else "", origin, row.callsign, volume))
    return tuple(arrivals)


@lru_cache(maxsize=1)
def _auh_queues():
    lag = TAXI_MIN + DEPLANE_MIN + HALLS["AUH"]["A"].walk_min
    return auh_mix.queues(_auh_arrivals(), lag, SLOT_MIN, _profiles()[1]["AUH"])


@lru_cache(maxsize=1)
def _profiles():
    """Hub observations supply demand. Route rows only supply metadata."""
    from air import opensky_profile as op

    period = profile_period()
    if not period or len(period) != 2 or (date.fromisoformat(period[1]) - date.fromisoformat(period[0])).days != 6:
        raise QueueUnavailable("A seven-day hub sample is required")
    transfers = op.read_table(Path(__file__).with_name("connecting_ratio.csv"))
    # The latest annual airport-wide estimate applies until calibrated local
    # data is available. A route-specific row must never become a hub default.
    ratios = {r.airport: float(r.connect_share) for r in transfers.sort_values("period").itertuples()
              if r.airport in HALLS and r.airline_icao == r.origin_country == "*"
              and len(r.period) == 4 and r.period.isdigit()}
    assign = op.make_terminal_lookup(*op.load_terminal_tables())
    by_airline = op.make_airline_seat_lookup()
    by_type = op.make_aircraft_seat_lookup()
    routes = {(r.destination_icao, r.callsign): r for r in op.read_table(op.LONG_HAUL_CSV).itertuples()}
    demand = {(ap, t): [0.0] * SLOTS_WEEK for ap in HALLS for t in HALLS[ap]}
    for arrival in _auh_arrivals():
        demand["AUH", "A"][arrival.minute // SLOT_MIN] += arrival.passengers
    for row in op.read_table(op.HUB_ARRIVALS_CSV).itertuples():
        ap = op.iata_code(row.hub_icao)
        if ap not in HALLS or ap == "AUH":
            continue
        route = routes.get((row.hub_icao, row.callsign))
        aircraft = route.typecode if route else ""
        if not op.is_passenger_flight(row.callsign, aircraft):
            continue
        origin = row.origin_icao or (route.origin_icao if route else "")
        if op.AIRPORT_COUNTRY.get(origin) == op.AIRPORT_COUNTRY[row.hub_icao]:
            continue
        airline = route.airline_icao if route else row.callsign[:3]
        terminal = (route and route.terminal) or assign(ap, airline, origin)
        if terminal not in HALLS[ap]:
            if len(HALLS[ap]) != 1:
                continue  # No reliable way to place an unmapped flight at DXB.
            terminal = next(iter(HALLS[ap]))
        seats = by_airline.get((airline, aircraft), by_type.get(aircraft, op.DEFAULT_SEATS))
        days = row.days_seen.split()
        hour, minute = map(int, row.typical_arrival_local.split(":"))
        if not days or not 0 <= hour < 24 or not 0 <= minute < 60 or int(row.landings) < len(days):
            raise QueueUnavailable("Invalid arrival sample")
        # Multiple landings of a callsign on one weekday lose their dates in
        # the source. Preserve the weekly total across observed weekdays.
        passengers = seats * op.LOAD_FACTOR * int(row.landings) / len(days)
        for weekday in days:
            slot = (DAYS.index(weekday) * 1440 + hour * 60 + minute) // SLOT_MIN
            demand[ap, terminal][slot] += passengers
    return demand, ratios, period


def _simulate(landings, hall, egate, bypass, *, at_border=False, channel_demand=False):
    """Hourly staffing follows typical local border demand. Backlogs wrap weekly."""
    seconds = hall.gate_seconds if egate else DESK_SECONDS
    maximum = (hall.gates if egate else hall.desks) * 3600 / seconds
    lag = 0 if at_border else TAXI_MIN + DEPLANE_MIN + hall.walk_min
    fraction = 1.0 if channel_demand else (1 - DESK_SHARE if egate else DESK_SHARE)
    counts = [volume * fraction for volume in landings]
    if len(counts) != SLOTS_WEEK or not 0 <= bypass < 1:
        raise QueueUnavailable("Incomplete weekly demand or invalid transfer share")
    per_day = 24 * SLOTS_HOUR
    if any(sum(counts[i:i + per_day]) <= 0 for i in range(0, SLOTS_WEEK, per_day)):
        raise QueueUnavailable("Missing weekday in arrival sample")
    hourly = [0.0] * 24
    for i, count in enumerate(counts):
        hour, minute = divmod(i * SLOT_MIN + lag, 60)
        spill = max(0, minute + SLOT_MIN - 60) / SLOT_MIN
        hourly[hour % 24] += count * (1 - spill)
        hourly[(hour + 1) % 24] += count * spill
    # Normalise to each terminal's own peak so smaller halls can also staff up.
    peak = max(hourly)
    tiers = [TIERS[sum(value > peak * threshold for threshold in (.4, .6, .8))] for value in hourly]
    rates = [maximum * tier[2 if egate else 1] / 60 for tier in tiers for _ in range(SLOTS_HOUR)] * 7
    starts, net, load = simulate_week(counts, rates, lag, bypass)
    return starts, net, rates, load, tiers, seconds


@lru_cache(maxsize=10)
def _week(airport, terminal, egate):
    # Several offers can arrive on different worker threads on a cold start.
    with _profile_lock:
        demand, ratios, period = _profiles()
    bypass = ratios[airport]
    if airport == "AUH":
        hall = HALLS[airport][terminal]
        desks, gates, mix = _auh_queues()
        # AUH demand has already been shifted, discounted and split by channel.
        sim = _simulate(gates if egate else desks, hall, egate, 0, at_border=True, channel_demand=True)
        return (*sim, mix["transfer_share"], period)
    return (*_simulate(demand[airport, terminal], HALLS[airport][terminal], egate, bypass), bypass, period)


def estimate(airport, terminal, at_border, egate=None):
    """The caller supplies local time at passport control, including any assistance."""
    automated = egate is True
    try:
        starts, net, rates, load, tiers, seconds, bypass, period = _week(airport, terminal, automated)
    except (OSError, KeyError, ValueError, AttributeError) as exc:
        raise QueueUnavailable("Check the local hub profile and capacity") from exc
    minute = at_border.weekday() * 1440 + at_border.hour * 60 + at_border.minute
    i, offset = divmod(minute, SLOT_MIN)
    ahead = max(0.0, starts[i] + net[i] * offset / SLOT_MIN)
    wait = service_minutes(ahead, rates, i, offset)
    tier = tiers[at_border.hour]
    hall = HALLS[airport][terminal]
    mix = _auh_queues()[2] if airport == "AUH" else dict(transfer_share=bypass, desk_share=DESK_SHARE)
    return dict(status="uncalibrated", terminal=terminal, channel="eGate" if automated else "staffed",
                channel_assumed=egate is None, border_local=at_border.isoformat(timespec="minutes"),
                wait_min=round(wait, 2), processing_seconds=seconds, clearance_min=ceil(wait + seconds / 60),
                people_ahead=round(ahead), lanes=hall.gates if automated else hall.desks,
                tier=tier[0], open_share=tier[2 if automated else 1], capacity_per_hour=round(rates[i] * 60, 1),
                weekly_load=round(load, 4), profile_dates=period, **mix)
