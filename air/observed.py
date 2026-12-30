"""Project recorded clocks into local search dates without creating dated offers."""
from collections import defaultdict
from datetime import timedelta
from zoneinfo import ZoneInfo

from air import history, timetable as tt
from air.search import arrival_airports


def clock(day, value, airport):
    try:
        return tt.local(f"{day} {value}", airport)
    except ValueError:  # Missing, ambiguous or skipped local time
        return None


def starts(leg, arrival):
    """Return possible origin dates and the measured departure clock, if known."""
    a, b = leg["origin"], leg["destination"]
    off = leg.get("tracked_departure") or history.patterns().get((leg["flight"], a, b), {}).get("typical_departure_local")
    zone = ZoneInfo(tt.airports()[a]["tz"])
    last = arrival.astimezone(zone).date()
    if not off:
        # With only a landing, keep both possible dates for a flight under 24 hours.
        return [(last - timedelta(days=i), None) for i in (0, 1)]
    days = ([arrival.date() - timedelta(days=leg["arrival_day"])] if "arrival_day" in leg
            else [last, last - timedelta(days=1)])
    return [(d, start) for d in days if (start := clock(d, off, a))
            and 0 < tt.minutes(start, arrival) <= 1440]


def project(search, hubs, after, margin, period):
    airports = arrival_airports(search.destination_city, search.airport)
    dates = set(search.dates())
    deadline = tt.local(search.arrival_deadline, airports[0]) if search.arrival_deadline else None
    inbound = defaultdict(list)
    finals = []
    matches = {}
    tracks = 0
    for leg in history.database():
        a, b = leg["origin"], leg["destination"]
        tracked = leg.get("source") == "FR24"
        tracks += int(tracked)
        if b not in airports and b not in hubs:
            continue
        if a not in matches:
            matches[a] = tt.matches(a, search.origin)
        if b in airports and ((matches[a] and not search.long_layover) or b in hubs.get(a, ())):
            finals.append(leg)
        elif b in hubs and matches[a]:
            inbound[b].append(leg)

    anchor = search.arrival_date or search.departure_date
    days = [anchor + timedelta(days=i) for i in range(-search.flex_days, search.flex_days + 1)]
    if not search.arrival_date:
        days = [min(dates) + timedelta(days=i) for i in range(-1, (max(dates)-min(dates)).days + 5)]
    groups = defaultdict(list)
    targets = {}
    def stamp(dt):
        return dt.strftime("%Y-%m-%d %H:%M") if dt else None

    def add(first, final, landing, transfer=None, onward=None):
        origin = first["origin"]
        hub = final["origin"] if transfer else None
        gap = tt.minutes(transfer, onward) if transfer else None
        if transfer and not tt.connection(gap, search.long_layover)["matches_window"]:
            return
        preferred = search.landing_period in ("any", period(landing.strftime("%H:%M")))
        earliest = tt.local(after, origin) if after else None
        possible = []
        for day, start in starts(first, transfer or landing):
            if day not in dates or (earliest and tt.minutes(earliest, start or transfer or landing) < 0):
                continue
            possible.append(str(day))
            if preferred:
                key = (origin, hub, final["destination"], str(day), stamp(onward)[:10] if onward else None)
                targets[key] = dict(origin=origin, hub=hub, airport=final["destination"], preferred=True,
                                    departure_local=str(day), hub_departure_local=stamp(onward))
        if not possible:
            return
        legs = [first, final] if transfer else [final]
        groups[hub or "direct"].append(dict(
            flights=" ".join(x["flight"] for x in legs), origin=origin, hub=hub, airport=final["destination"],
            departure_local=stamp(start), search_dates=possible, hub_arrival_local=stamp(transfer),
            hub_departure_local=stamp(onward), connection_min=gap, landing_local=stamp(landing),
            preferred=preferred, sources=[x.get("source", "local history") for x in legs],
            observed_through=[x.get("last_seen_to") or x.get("last_seen") for x in legs]))

    for final in finals:
        a, b = final["origin"], final["destination"]
        for day in days:
            landing = clock(day, final["typical_arrival_local"], b)
            if not landing or (deadline and tt.minutes(landing, deadline) < margin):
                continue
            if matches[a]:
                add(final, final, landing)
                continue
            for dep_day, onward in starts(final, landing):
                if not onward:
                    continue
                for first in inbound[a]:
                    for delta in range(3 if search.long_layover else 2):
                        transfer = clock(dep_day - timedelta(days=delta), first["typical_arrival_local"], a)
                        if transfer:
                            add(first, final, landing, transfer, onward)
    for rows in groups.values():
        rows.sort(key=lambda r: (not r["preferred"], r["landing_local"][:10] != str(anchor),
                                 abs((r["connection_min"] or 120)-120), r["flights"]))
    ranked = history.interleave(groups[k] for k in sorted(groups, key=lambda h: h != "direct"))
    ranked.sort(key=lambda r: not r["preferred"])
    return dict(candidates=ranked[:60], total=len(ranked), preferred_count=sum(r["preferred"] for r in ranked),
                by_route={k:len(v) for k,v in groups.items()}, fr24_records=tracks,
                note="Historical local times only. Missing departures use possible search dates. Check actual dates, "
                     "transfer time, luggage, connection protection and fare with the seller."), list(targets.values())
