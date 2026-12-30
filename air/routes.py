"""Discover routes before asking a host for prices. No network or provider credentials."""
from collections import defaultdict
from functools import lru_cache
import re

from air import history, timetable as tt
from air.providers import Schedule
from air.search import PUBLISHED, arrival_airports


@lru_cache(maxsize=1)
def route_index():
    """Route-level observations include some services without a usable arrival clock."""
    data = defaultdict(set)
    for row in history.rows(history.ROOT / "global_flights_summary.csv"):
        start, end = row["Hub"], row["To"]
        if start in tt.airports() and end in tt.airports() and start != end:
            for value in row["Flight numbers"].split(","):
                number = tt.key(value)
                if re.fullmatch(r"[A-Z0-9]{2}[0-9]{1,4}[A-Z]?", number):
                    data[start, end].add(number)
    for leg in history.database():
        data[leg["origin"], leg["destination"]].add(leg["flight"])
    return {k: sorted(v) for k, v in data.items()}


def route_map(search, hubs):
    """Walk back from each destination. Route evidence is not a dated timetable."""
    airports = arrival_airports(search.destination_city, search.airport)
    index = route_index()
    starts = {code for code in {s for s, _ in index} if tt.matches(code, search.origin)}
    direct, transfers = [], []
    for (start, end), numbers in sorted(index.items()):
        if end not in airports:
            continue
        if start in starts:
            if not search.long_layover:
                direct.append(dict(origin=start, airport=end, flights=numbers))
        elif end in hubs.get(start, ()):
            for origin in sorted(starts):
                if (origin, start) in index:
                    transfers.append(dict(origin=origin, hub=start, airport=end,
                                          onward=numbers, inbound=index[origin, start]))
    return dict(direct=direct, transfers=transfers,
                evidence="Historical sectors only. Verify flight numbers, dates and through tickets.")


def period(clock):
    return "morning" if clock < "12:00" else "afternoon" if clock < "18:00" else "evening"


def build(search, legs, depart_after="", late_margin_min=15, *, hubs=None):
    """Construct every compatible pair within the supplied dated data, independent of fare access."""
    if len(legs) > 500:
        raise ValueError("Split the timetable into batches of at most 500 legs")
    airports = arrival_airports(search.destination_city, search.airport)
    if hubs is None:
        hubs = search.shortlist()["hubs"]
    by_hub = defaultdict(list)
    finals, candidates, missing = [], [], set()
    dates = set(search.dates())
    deadline = tt.local(search.arrival_deadline, airports[0]) if search.arrival_deadline else None
    for leg in tt.schedules(legs):
        if not re.fullmatch(r"https://[^/\s@?#]+(?:[/?#][^\s]*)?", leg.source):
            raise ValueError("Dated route legs require a public HTTPS timetable source")
        if leg.destination in airports:
            if search.arrival_date and abs((leg.arrival.date() - search.arrival_date).days) > search.flex_days:
                continue
            if deadline and tt.minutes(leg.arrival, deadline) < late_margin_min:
                continue
            finals.append(leg)
        elif tt.matches(leg.origin, search.origin) and leg.destination in hubs:
            by_hub[leg.destination].append(leg)

    def add(first, final):
        start = first or final
        if start.departure.date() not in dates:
            return
        if depart_after and tt.minutes(tt.local(depart_after, start.origin), start.departure) < 0:
            return
        gap = tt.minutes(first.arrival, final.departure) if first else None
        if gap is not None and not tt.connection(gap, search.long_layover)["matches_window"]:
            return
        if len(candidates) >= 250:
            raise ValueError("More than 250 routes. Split the dated legs by arrival airport or hub.")
        offer = Schedule(flights=(first.flight + " " if first else "") + final.flight,
                         origin=start.origin, airport=final.destination, terminal=final.terminal,
                         departure_local=start.departure_local, landing_local=final.arrival_local,
                         hub=first.destination if first else None,
                         hub_arrival_local=first.arrival_local if first else None,
                         hub_departure_local=final.departure_local if first else None,
                         connection_min=gap, provider=PUBLISHED, source_url=final.source)
        preferred = search.landing_period in ("any", period(final.arrival.strftime("%H:%M")))
        candidates.append((offer, dict(flights=offer.flights, origin=offer.origin, hub=offer.hub,
                                       airport=offer.airport, departure_local=offer.departure_local,
                                       landing_local=offer.landing_london, connection_min=gap,
                                       hub_arrival_local=offer.hub_arrival_local,
                                       hub_departure_local=offer.hub_departure_local,
                                       duration_min=tt.minutes(start.departure, final.arrival),
                                       preferred=preferred, sources=([first.source] if first else []) + [final.source],
                                       ticket_check="Check the connecting flight and luggage rules" if first else "Check availability")))

    for final in finals:
        if tt.matches(final.origin, search.origin):
            if not search.long_layover:
                add(None, final)
        elif final.destination in hubs.get(final.origin, ()):
            before = len(candidates)
            for first in by_hub[final.origin]:
                add(first, final)
            if len(candidates) == before:
                missing.add(final.origin)
    candidates.sort(key=lambda x: (not x[1]["preferred"], x[1]["duration_min"]))
    return [o for o, _ in candidates], dict(
        candidates=[r for _, r in candidates], unmatched_onward_hubs=sorted(missing),
        connection_window_min=list(tt.window(search.long_layover)),
        note="One stop maximum. Time-compatible pairs require ticket and minimum connection checks.")


def discover(search, legs, depart_after, margin, hubs):
    if margin < 0:
        raise ValueError("Use a nonnegative delay allowance")
    _, dated = build(search, legs, depart_after, margin, hubs=hubs)
    return dict(observed=route_map(search, hubs), dated=dated, allowed_hubs=hubs,
                verify_first="Never discover additional hubs. Verify only the listed hubs. Check dated schedules for direct flights and hub-to-destination legs, then inbound legs. "
                "Use route_legs with dated sources. Keep provisional leads separate from schedules.",
                price_next="Ask each selected provider for the same two legs together. Use its multi-city search "
                "or verify the same one-stop journey. Never sum separate leg prices or assume one ticket.")
