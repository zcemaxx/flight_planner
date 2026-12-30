"""Historic observations are leads for a connector query, never dated schedules."""
import csv
import json
import os
import re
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
    records = {(r["origin"], r["destination"], r["flight"]): r for r in merged(ROOT)}
    secret = Path("/etc/secrets/triplanner-fr24.csv")
    default = secret if secret.is_file() else ROOT / "private_history" / "observed_flights.csv"
    path = Path(os.environ.get("TRIPLANNER_FR24_HISTORY") or default)
    if path.is_file():
        for row in tracked_rows(path):
            key = row["origin"], row["destination"], row["flight"]
            row["terminal"] = records.get(key, {}).get("terminal", "")
            records[key] = row
    return list(records.values())


def tracked_rows(path):
    """Read completed sectors only. Never infer a reverse flight from a departure."""
    for raw in rows(path):
        try:
            a, b = raw["origin"], raw["destination"]
            flight = tt.key(raw["flight_number"])
            if (raw["source"] != "FR24_light_observed" or raw.get("status", "complete") != "complete"
                    or a == b or a not in tt.airports() or b not in tt.airports()
                    or not re.fullmatch(r"[A-Z0-9]{2}[0-9]{1,4}[A-Z]?", flight)):
                continue
            off, landing = raw["takeoff_local"], raw["landing_local"]
            offset = int(raw["arrival_day"])
            if offset not in (-1, 0, 1, 2):
                continue
            day = max(date.fromisoformat(d) for d in re.split(r"[|,; ]+", raw["observed_dates"].strip()))
            end = day + timedelta(days=offset)
            duration = tt.minutes(tt.local(f"{day} {off}", a), tt.local(f"{end} {landing}", b))
            if not 0 < duration <= 1440:
                continue
        except (KeyError, ValueError, TypeError, OverflowError, AttributeError):
            continue
        yield dict(origin=a, destination=b, flight=flight, terminal="", timezone=tt.airports()[b]["tz"],
                   last_seen=str(end), last_seen_from=str(end), last_seen_to=str(end),
                   tracked_departure=off, typical_arrival_local=landing, arrival_day=offset, source="FR24")


@lru_cache(maxsize=1)
def patterns():
    """Keep the weekly sample separate from the cumulative last-seen archive."""
    codes = {a["icao"]: code for code, a in tt.airports().items() if a["icao"]}
    arrivals = {(r["callsign"], r["airport"]): r for r in rows(ROOT / "flight_days.csv")}
    arrivals.update({(r["callsign"], codes.get(r["hub_icao"])): r
                     for r in rows(ROOT / "hub_arrivals.csv")})
    departures = {(r["callsign"], r["hub_icao"], r["destination_icao"]): r
                  for r in rows(ROOT / "hub_departures.csv")}
    sample = json.loads((ROOT / "hourly_profile_meta.json").read_text())["days"]
    out = {}
    for route in rows(ROOT / "long_haul_flights.csv"):
        origin, dest = route["origin_icao"], route["destination_icao"]
        key = tt.key(route["flight_number"]), codes.get(origin), codes.get(dest)
        a = arrivals.get((route["callsign"], key[2]))
        if not a or a.get("origin_icao", origin) != origin:
            continue
        info = dict(sample_utc=sample, arrival_weekdays=a["days_seen"].split(),
                    observed_landings=int(a["landings"]))
        d = departures.get((route["callsign"], origin, dest))
        if d and tt.key(d["flight_number"]) == key[0]:
            info.update(typical_departure_local=d["typical_departure_local"],
                        departure_weekdays=d["days_seen"].split())
        out[key] = info
    return out


def transfer_pattern(legs, long_layover):
    """Check typical hub-local clocks only. This cannot verify a through ticket."""
    if len(legs) != 2:
        return None
    first, last = legs
    start = first.get("typical_arrival_local")
    stop = last.get("typical_departure_local")
    if not start or not stop:
        return None
    if not first.get("arrival_weekdays") or not last.get("departure_weekdays"):
        return None
    try:
        a, b = [datetime.strptime(t, "%H:%M") for t in (start, stop)]
    except ValueError:
        return None
    weekdays = "Mon Tue Wed Thu Fri Sat Sun".split()
    options = []
    for offset in (0, 1):
        gap = int((b + timedelta(days=offset) - a).total_seconds() / 60)
        if gap <= 0 or not tt.connection(gap, long_layover)["matches_window"]:
            continue
        overlap = [day for i, day in enumerate(weekdays) if day in first.get("arrival_weekdays", [])
                   and weekdays[(i + offset) % 7] in last.get("departure_weekdays", [])]
        if overlap:
            options.append(dict(typical_gap_min=gap, hub_arrival_weekdays=overlap))
    return options or []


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
        profile = patterns().get((leg["flight"], leg["origin"], leg["destination"]), {})
        if leg.get("tracked_departure"):
            profile = dict(typical_departure_local=leg["tracked_departure"])
        result = dict(leg, flags=flags, observed_season=season(upper) if season(lower) == season(upper) else None,
                      target_season=season(travel_day), **profile)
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
    # A poor historical match is still worth a targeted dated search.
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
    for inbound in by_hub.values():
        for connections in inbound.values():
            connections.sort(key=lambda pair: transfer_pattern(pair, long_layover) == [])
    connecting = interleave(interleave(inbound.values()) for inbound in by_hub.values())
    reserve = min(len(by_hub), max(0, limit - int(bool(direct))))
    split = max(0, limit - reserve)
    ranked = direct[:split] + connecting + direct[split:]
    results = []
    for legs in ranked:
        if len(results) >= limit:
            break
        end = legs[-1]
        pattern = transfer_pattern(legs, long_layover)
        if pattern == []:
            continue
        results.append(dict(flights=" ".join(l["flight"] for l in legs), origin=legs[0]["origin"],
                            hub=end["origin"] if len(legs) > 1 else None, airport=end["destination"],
                            terminal=end["terminal"], legs=legs, status=LABEL, transfer_pattern=pattern,
                            hint="Check transfer and minimum time" if len(legs) > 1 else "Direct"))
    hubs = {hub: sorted({leg["destination"] for leg in finals if leg["origin"] == hub})
            for hub in sorted(by_hub)}
    return dict(flights=results, hubs=hubs, origin=origin, departure_date=travel_day.isoformat(),
                source="historic", status=LABEL, latest_that_works=None, truncated=len(options) > limit,
                note="Only the individual legs were observed. Verify dates, times, transfers, terminals and "
                     "fares with the airline or a connected flight search.")
