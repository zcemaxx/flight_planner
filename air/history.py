"""Historic observations are leads for a connector query, never dated schedules."""
import csv
import json
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from itertools import zip_longest
from pathlib import Path
from zoneinfo import ZoneInfo

from air import timetable as tt
from air.hubs import HUBS
from air.registry import ENABLED

ROOT = Path(__file__).parent
LABEL = "historically operated, not verified"


def season(day):
    def sunday(month):
        end = date(day.year, month, 31)
        return end - timedelta(days=(end.weekday() + 1) % 7)
    if sunday(3) <= day < sunday(10):
        return f"S{day.year % 100:02}"
    return f"W{(day.year - (day < sunday(3))) % 100:02}"


def rows(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        yield from csv.DictReader(stream)


def last_seen_window(row, days, zone):
    """Bounds for the latest local observation, including legacy weekday-only rows."""
    if row.get("last_seen"):
        exact = date.fromisoformat(row["last_seen"])
        return exact, exact
    start, end = (datetime.fromisoformat(d).replace(tzinfo=timezone.utc) for d in days)
    first = start.astimezone(zone).date()
    last = (end + timedelta(days=1, seconds=-1)).astimezone(zone).date()
    possible = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    names = "Mon Tue Wed Thu Fri Sat Sun".split()
    # A seven-day UTC sample can span two local Fridays. A weekday set
    # proves each named day occurred, but a median clock cannot pick a Friday.
    seen = set(row["days_seen"].split())
    earliest = {}
    latest = None
    for day in possible:
        name = names[day.weekday()]
        if name in seen:
            earliest.setdefault(name, day)
            latest = day
    if not earliest or earliest.keys() != seen:
        return None
    return max(earliest.values()), latest


def snapshot(folder=ROOT):
    days = json.loads((folder / "hourly_profile_meta.json").read_text())["days"]
    codes = {v["icao"]: k for k, v in tt.airports().items() if v["icao"]}
    sightings = {(r["callsign"], r["airport"]): r for r in rows(folder / "flight_days.csv")}
    sightings.update({(r["callsign"], codes.get(r["hub_icao"])): r
                      for r in rows(folder / "hub_arrivals.csv")})
    for route in rows(folder / "long_haul_flights.csv"):
        origin = codes.get(route["origin_icao"])
        dest = codes.get(route["destination_icao"])
        seen = sightings.get((route["callsign"], dest))
        if not (origin and dest and seen and route["flight_number"]):
            continue
        if seen.get("origin_icao") and seen["origin_icao"] != route["origin_icao"]:
            continue
        zone = tt.airports()[dest]["tz"]
        window = last_seen_window(seen, days, ZoneInfo(zone))
        if window:
            lower, upper = window
            yield dict(flight=tt.key(route["flight_number"]), origin=origin, destination=dest,
                       terminal=route["terminal"], timezone=zone,
                       last_seen=upper.isoformat() if lower == upper else "",
                       last_seen_from=lower.isoformat(), last_seen_to=upper.isoformat(),
                       typical_arrival_local=seen.get("typical_arrival_local") or route["typical_arrival_local"])


def merged(folder):
    records = {}
    path = folder / "history.csv"
    for leg in [*(rows(path) if path.exists() else ()), *snapshot(folder)]:
        key = leg["origin"], leg["destination"], leg["flight"]
        # Older history.csv files only have exact last_seen values.
        leg.setdefault("last_seen_from", leg["last_seen"])
        leg.setdefault("last_seen_to", leg["last_seen"])
        prior = records.get(key)
        if not prior or prior["last_seen_to"] <= leg["last_seen_to"]:
            records[key] = leg
        if prior:
            combined = records[key]
            combined["last_seen_from"] = max(prior["last_seen_from"], leg["last_seen_from"])
            if combined["last_seen_from"] == combined["last_seen_to"]:
                combined["last_seen"] = combined["last_seen_to"]
    return list(records.values())


def write_snapshot(folder):
    records = merged(folder)
    if not records:
        raise ValueError("Empty history")
    with (folder / "history.csv").open("w", encoding="utf-8", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=list(records[0]))
        writer.writeheader()
        writer.writerows(records)


@lru_cache(maxsize=1)
def database():
    return merged(ROOT)


def interleave(groups):
    return [item for row in zip_longest(*groups) for item in row if item]


def shortlist(origin, travel_day, airport="", via=None, long_layover=False, limit=20, today=None):
    today = today or datetime.now(timezone.utc).date()
    arrivals = {airport} if airport else ENABLED
    firsts = defaultdict(list)
    finals = []
    for leg in database():
        dest = leg["destination"]
        if dest in arrivals:
            finals.append(leg)
        elif (dest in HUBS and tt.matches(leg["origin"], origin)
              and not tt.matches(dest, origin) and (not via or any(tt.matches(dest, h) for h in via))):
            firsts[dest].append(leg)

    def annotate(leg):
        lower = date.fromisoformat(leg.get("last_seen_from") or leg["last_seen"])
        upper = date.fromisoformat(leg.get("last_seen_to") or leg["last_seen"])
        flags = []
        if lower != upper:
            flags.append("uncertain last observation date")
        if (today - upper).days > 28:
            flags.append("last seen more than 28 days ago")
        elif (today - lower).days > 28:
            flags.append("possibly more than 28 days old")
        if season(lower) != season(upper):
            flags.append("uncertain IATA season")
        elif season(upper) != season(travel_day):
            flags.append("different IATA season")
        result = dict(leg, flags=flags)
        if result["last_seen"]:
            result.pop("last_seen_from", None)
            result.pop("last_seen_to", None)
        else:
            result["last_seen"] = None
        return result

    options = []
    for last in finals:
        if tt.matches(last["origin"], origin):
            if not long_layover:
                options.append([annotate(last)])
        else:
            for first in firsts[last["origin"]]:
                options.append([annotate(first), annotate(last)])
    options.sort(key=lambda legs: (any(l["flags"] for l in legs),
                                   legs[0]["flight"][:2] != legs[-1]["flight"][:2],
                                   -min(date.fromisoformat(l["last_seen"] or l["last_seen_from"]).toordinal()
                                        for l in legs)))
    # Preserve hub coverage before applying the display limit. A busy hub
    # can otherwise fill every remaining slot with similar combinations.
    direct = []
    by_hub = defaultdict(lambda: defaultdict(list))
    for legs in options:
        if len(legs) == 1:
            direct.append(legs)
        else:
            by_hub[legs[-1]["origin"]][legs[0]["flight"]].append(legs)
    ranked = direct + interleave(interleave(inbound.values()) for inbound in by_hub.values())
    results = []
    for legs in ranked[:limit]:
        end = legs[-1]
        results.append(dict(flights=" ".join(l["flight"] for l in legs), origin=legs[0]["origin"],
                            hub=end["origin"] if len(legs) > 1 else None, airport=end["destination"],
                            terminal=end["terminal"], legs=legs, status=LABEL,
                            hint="Check transfer and minimum time" if len(legs) > 1 else "Direct"))
    hubs = {hub: sorted({leg["destination"] for leg in finals if leg["origin"] == hub})
            for hub in sorted(by_hub)}
    return dict(flights=results, hubs=hubs, origin=origin, departure_date=travel_day.isoformat(),
                source="historic", status=LABEL, latest_that_works=None, truncated=len(options) > limit,
                note="Only the individual legs were observed. Verify dates, times, transfers, terminals and "
                     "fares with a connected flight search. Connect one if unavailable.")
