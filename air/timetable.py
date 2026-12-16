"""Dated schedules determine all flight pairings. Apply delay scenarios after matching."""
import csv
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
import re
import statistics
import unicodedata
from zoneinfo import ZoneInfo

import airportsdata
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ROOT = Path(__file__).resolve().parent
UTC = timezone.utc
LONDON = {"LHR": ("T2", "T3", "T4", "T5"), "LGW": ("N", "S")}
CONNECTION_TOLERANCE_MIN = 10
CONNECTION_WINDOW = {"normal": (45, 240), "long": (240, 1440)}


def window(long_layover):
    low, high = CONNECTION_WINDOW["long" if long_layover else "normal"]
    return low - CONNECTION_TOLERANCE_MIN, high + CONNECTION_TOLERANCE_MIN


def connection(gap, long_layover=False):
    low, high = window(long_layover)
    return {"connection_min": gap, "matches_window": low <= gap <= high,
            "classification": "tight" if gap < 45 else "normal" if gap < 240 else "long",
            "overlap": window(True)[0] <= gap <= window(False)[1]}


@lru_cache(maxsize=1)
def airports():
    return airportsdata.load("IATA")


def plain(s):
    return "".join(c for c in unicodedata.normalize("NFKD", s.strip().lower())
                   if not unicodedata.combining(c))


def matches(code, place):
    a = airports()[code]
    q = plain(place)
    return bool(q) and (q in {plain(code), plain(a["icao"]), plain(a["city"]), plain(a["name"])}
                        or (len(q) >= 4 and bool(re.search(r"\b" + re.escape(q) + r"\b", plain(a["name"])))))


def key(text):
    return re.sub(r"^([A-Z0-9]{2})0*(\d+)$", r"\1\2", text.upper().replace(" ", ""))


def local(value, airport):
    """Validate local calendar date and time. Offsets disambiguate clock changes."""
    if airport not in airports():
        raise ValueError(f"Expected a three-letter IATA airport code, got {airport}")
    zone = ZoneInfo(airports()[airport]["tz"])
    if not re.fullmatch(r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d(?:[+-]\d\d:\d\d|Z)?", value):
        raise ValueError("Use YYYY-MM-DD HH:MM with optional local UTC offset")
    dt = datetime.fromisoformat(value)
    if dt.tzinfo:
        converted = dt.astimezone(zone)
        if converted.utcoffset() != dt.utcoffset():
            raise ValueError(f"Incorrect UTC offset at {airport}")
        return converted
    result = dt.replace(tzinfo=zone)
    if result.astimezone(UTC).astimezone(zone).replace(tzinfo=None) != dt:
        raise ValueError("Nonexistent local time")
    if result.utcoffset() != result.replace(fold=1).utcoffset():
        raise ValueError("Ambiguous local time. Include the UTC offset.")
    return result


def minutes(start, end):
    return int((end.astimezone(UTC) - start.astimezone(UTC)).total_seconds() / 60)


class Leg(BaseModel):
    """Scheduled leg. Use airport-local dates and IATA codes. Terminal is at arrival."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, frozen=True)
    flight: str = Field(min_length=2, max_length=20)
    origin: str
    destination: str
    departure_local: str
    arrival_local: str
    terminal: str = ""
    source: str = Field(min_length=1, max_length=300)
    callsign: str = ""

    @field_validator("origin","destination","terminal","callsign","flight")
    @classmethod
    def uppercase(cls, v):
        return v.upper()

    @property
    def departure(self):
        return local(self.departure_local, self.origin)

    @property
    def arrival(self):
        return local(self.arrival_local, self.destination)

    @model_validator(mode="after")
    def check_leg(self):
        if self.origin == self.destination or minutes(self.departure, self.arrival) <= 0:
            raise ValueError("Check airport codes and dated scheduled times")
        if self.destination in LONDON and self.terminal not in LONDON[self.destination]:
            raise ValueError("London arrival terminal required (T2–T5 or N/S)")
        return self


def observations(number, day):
    """FR24 Flight Summary Full. Sandbox records are never itinerary matches."""
    import os
    import requests
    from datetime import timedelta
    flight = key(number)
    if not re.fullmatch(r"[A-Z0-9]{2,3}[0-9]{1,4}[A-Z]?", flight):
        raise ValueError("Enter one airline flight number")
    token = os.getenv("FR24_API_TOKEN", "").strip().strip("\"'").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    mode = os.getenv("FR24_MODE", "sandbox").strip().lower()
    result = dict(matches=[], observations=[], source="FR24 Flight Summary Full", mode=mode)
    now = datetime.now(UTC)
    if day and day > (now + timedelta(hours=14)).date():
        return dict(result, note="Future flight. Supply dated scheduled legs.")
    if not token or mode not in ("sandbox", "production"):
        return dict(result, note="Configure FR24_API_TOKEN and FR24_MODE on the server.")
    end = min(now, datetime(day.year, day.month, day.day, tzinfo=UTC) + timedelta(hours=36)) if day else now
    start = end - timedelta(days=4)
    try:
        response = requests.get("https://fr24api.flightradar24.com/api/flight-summary/full",
            headers={"Authorization":"Bearer "+token, "Accept-Version":"v1",
                     "Accept":"application/json","User-Agent":"flight-planner/1.0 (MCP)"},
            params={"flights":flight, "limit":10, "flight_datetime_from":start.strftime("%Y-%m-%dT%H:%M:%S"),
                    "flight_datetime_to":end.strftime("%Y-%m-%dT%H:%M:%S")}, timeout=15)
        response.raise_for_status()
        rows = response.json()["data"]
        if not isinstance(rows,list):
            raise ValueError()
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return dict(result, note="FR24 unavailable. Check the server token and API access.")
    if mode == "sandbox":
        return dict(result, sample_count=len(rows), note="Sandbox sample only. No verified flight matches.")
    for row in rows:
        if not isinstance(row,dict) or key(row.get("flight") or "") != flight:
            continue
        dest = row.get("dest_iata_actual") or row.get("dest_iata")
        if dest not in airports() or not row.get("datetime_landed"):
            continue
        try:
            dt = datetime.fromisoformat(row["datetime_landed"].replace("Z","+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            arrival = dt.astimezone(ZoneInfo(airports()[dest]["tz"]))
        except (ValueError, AttributeError, KeyError):
            continue
        if not day or arrival.date() == day:
            result["observations"].append(dict(flight=flight, origin=row.get("orig_iata"),
                destination=dest, landed_local=arrival.isoformat()))
    return dict(result, note="Observed landings only. Supply scheduled legs for connections.")


def schedules(supplied=None):
    records = supplied or []
    unique = {}
    for leg in records:
        ident = (key(leg.flight), leg.origin, leg.destination, leg.departure.date())
        old = unique.get(ident)
        if old and (old.departure_local, old.arrival_local, old.terminal) != (
                leg.departure_local, leg.arrival_local, leg.terminal):
            raise ValueError(f"Conflicting schedules for {leg.flight} on {leg.departure.date()}")
        unique[ident] = leg
    return list(unique.values())


def pair(legs, origin, day, via, airport="", long_layover=False):
    """Only scheduled instants are used here, even if observations are available."""
    firsts = {}
    for first in legs:
        if matches(first.origin, origin) and any(matches(first.destination, h) for h in via):
            firsts.setdefault(first.destination, []).append(first)
    for last in legs:
        if last.destination not in LONDON or (airport and airport != last.destination):
            continue
        if last.arrival.date() != day:
            continue
        if matches(last.origin, origin):
            if not long_layover:
                yield None, last, None
            continue
        for first in firsts.get(last.origin, []):
            details = connection(minutes(first.arrival, last.departure), long_layover)
            if details["matches_window"]:
                yield first, last, details


def delay_index(archive, actuals):
    """Match each OpenSky observation to at most one dated scheduled arrival."""
    by_id = {}
    for leg in archive:
        if leg.callsign:
            dest = leg.destination if leg.destination in LONDON else airports()[leg.destination]["icao"]
            by_id.setdefault((leg.callsign, dest), []).append(leg)
    index = {}
    for code, dest, actual in actuals:
        candidates = [(leg, (actual - leg.arrival.astimezone(UTC)).total_seconds()/60)
                      for leg in by_id.get((code, dest), ())]
        candidates = [(leg, diff) for leg, diff in candidates if -120 <= diff <= 720]
        if len(candidates) == 1:
            leg, diff = candidates[0]
            index.setdefault((key(leg.flight), leg.origin, leg.destination), {}).setdefault(
                leg.arrival.astimezone(UTC), []).append((actual, diff))
    return index


def _sample(leg, index, anchor):
    entries = index.get((key(leg.flight), leg.origin, leg.destination), {})
    values = [obs[0][1] for date, obs in entries.items()
              if len(obs) == 1 and date < anchor and obs[0][0] < anchor]
    # Historical lastSeen is an arrival proxy. Never credit an early arrival.
    return {"samples": len(values),
            "delay_min": max(0, round(statistics.median(values))) if len(values) >= 3 else None}


def append_delay_stats(table, actuals, airport_column):
    """Keep aggregate delay statistics in the existing refresh outputs. No raw tracks."""
    archive = schedules()
    index = delay_index(archive, actuals)
    routes = {}
    for leg in archive:
        dest = leg.destination if leg.destination in LONDON else airports()[leg.destination]["icao"]
        if leg.callsign:
            routes.setdefault((leg.callsign, dest), {})[(key(leg.flight),leg.origin)] = leg
    fields = []
    for row in table.to_dict("records"):
        flight, origin, count, value = "", "", 0, ""
        options = routes.get((row["callsign"], row[airport_column]), {})
        if len(options) == 1:
            (flight,origin),leg = next(iter(options.items()))
            stats = _sample(leg, index, datetime.now(UTC))
            count = stats["samples"]
            if stats["delay_min"] is not None:
                value = stats["delay_min"]
        fields.append((flight,origin,count,value))
    for i, col in enumerate(("delay_flight","delay_origin","delay_samples","delay_median_min")):
        table[col] = [f[i] for f in fields]


def load_delays():
    """Ignore legacy flight-duration fields and profiles without paired observations."""
    result = {}
    for filename, column in (("flight_days.csv","airport"), ("hub_arrivals.csv","hub_icao")):
        path = ROOT / filename
        if not path.exists():
            continue
        with path.open(encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                if not row.get("delay_flight"):
                    continue
                try:
                    samples = int(row["delay_samples"])
                    value = int(row["delay_median_min"]) if samples >= 3 else None
                except (KeyError, TypeError, ValueError):
                    continue
                if samples < 0 or (value is not None and not 0 <= value <= 720):
                    continue
                k = (row["delay_flight"],row["delay_origin"],row[column])
                if samples > result.get(k,{}).get("samples",0):
                    result[k] = {"samples":samples,"delay_min":value}
    return result


def delay(leg, history):
    dest = leg.destination if leg.destination in LONDON else airports()[leg.destination]["icao"]
    return history.get((key(leg.flight),leg.origin,dest), {"samples":0,"delay_min":None})
