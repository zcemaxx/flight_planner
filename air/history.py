"""Historic observations are leads for a connector query, never dated schedules."""
import csv
import json
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from air import timetable as tt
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


def last_date(row, days, zone):
    if row.get("last_seen"):
        return date.fromisoformat(row["last_seen"])
    # Legacy reports only stored weekday sets. Use dates that are uniquely
    # identified inside the observed UTC window, never the CSV access date.
    start, end = (datetime.fromisoformat(d).replace(tzinfo=timezone.utc) for d in days)
    first = start.astimezone(zone).date()
    last = (end + timedelta(days=1, seconds=-1)).astimezone(zone).date()
    possible = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    names = "Mon Tue Wed Thu Fri Sat Sun".split()
    matching = [d for d in possible if names[d.weekday()] in row["days_seen"].split()]
    if not matching:
        return None
    if matching[-1] - matching[0] >= timedelta(days=7):
        # The boundary weekday can belong to either end. Only use the
        # later date if the observation count proves both ends were seen.
        if int(row["landings"]) != len(matching):
            return None
    return matching[-1]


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
        day = last_date(seen, days, ZoneInfo(zone))
        if day:
            yield dict(flight=tt.key(route["flight_number"]), origin=origin, destination=dest,
                       terminal=route["terminal"], last_seen=day.isoformat(), timezone=zone,
                       typical_arrival_local=seen.get("typical_arrival_local") or route["typical_arrival_local"])


def merged(folder):
    records = {}
    path = folder / "history.csv"
    for leg in [*(rows(path) if path.exists() else ()), *snapshot(folder)]:
        key = leg["origin"], leg["destination"], leg["flight"]
        if key not in records or records[key]["last_seen"] <= leg["last_seen"]:
            records[key] = leg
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


def shortlist(origin, travel_day, airport="", via=None, long_layover=False, limit=20, today=None):
    today = today or datetime.now(timezone.utc).date()
    firsts = defaultdict(list)
    finals = []
    for leg in database():
        dest = leg["destination"]
        if dest in ENABLED and (not airport or airport == dest):
            finals.append(leg)
        elif tt.matches(leg["origin"], origin) and (not via or any(tt.matches(dest, h) for h in via)):
            firsts[dest].append(leg)

    def annotate(leg):
        last = date.fromisoformat(leg["last_seen"])
        flags = []
        if (today - last).days > 28:
            flags.append("last seen more than 28 days ago")
        if season(last) != season(travel_day):
            flags.append("different IATA season")
        return dict(leg, flags=flags)

    options = []
    for last in finals:
        if tt.matches(last["origin"], origin):
            if not long_layover:
                options.append([annotate(last)])
        else:
            for first in firsts[last["origin"]]:
                options.append([annotate(first), annotate(last)])
    options.sort(key=lambda legs: (any(l["flags"] for l in legs), len(legs),
                                   legs[0]["flight"][:2] != legs[-1]["flight"][:2],
                                   -min(date.fromisoformat(l["last_seen"]).toordinal() for l in legs)))
    results = []
    for legs in options[:limit]:
        end = legs[-1]
        results.append(dict(flights=" ".join(l["flight"] for l in legs), origin=legs[0]["origin"],
                            hub=end["origin"] if len(legs) > 1 else None, airport=end["destination"],
                            terminal=end["terminal"], legs=legs, status=LABEL,
                            hint="Check transfer and minimum time" if len(legs) > 1 else "Direct"))
    return dict(flights=results, origin=origin, departure_date=travel_day.isoformat(),
                source="historic", status=LABEL, latest_that_works=None, truncated=len(options) > limit,
                note="Only the individual legs were observed. Verify dates, times, transfers, terminals and "
                     "fares with a connected flight search. Connect one if unavailable.")
