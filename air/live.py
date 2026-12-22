"""Confirmed inbound flights only. Never expose raw FR24 responses."""
from datetime import datetime, timedelta, timezone
import os
import re
from threading import Lock
from time import monotonic
from zoneinfo import ZoneInfo

import requests

from air.registry import ENABLED
from air.hubs import HUBS
from air import timetable as tt
import usage

_cache = {}
_lock = Lock()
UTC = timezone.utc
BASE = "https://fr24api.flightradar24.com/api/"


def airport_config(airport):
    if airport in HUBS:
        data = tt.airports()[airport]
        return {"timezone": data["tz"], "icao": data["icao"]}
    return ENABLED[airport]


def instant(value):
    t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def fetch(path, params, token):
    day = usage.reserve()
    credits, failed = 0, True
    try:
        response = requests.get(BASE + path, headers={"Authorization": "Bearer " + token,
                                "Accept-Version": "v1", "Accept": "application/json"},
                                params=params, timeout=8, allow_redirects=False)
        response.raise_for_status()
        rows = response.json()["data"]
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError()
        # Full live positions cost 8 per row. Summary light (recent only)
        # costs 1 per active record or 2 per ended record. Empty queries cost 1.
        credits = max(1, sum(8 if path.startswith("live/") else
                             (2 if r.get("flight_ended") else 1) for r in rows))
        failed = False
        return rows
    except (requests.RequestException, KeyError, TypeError, ValueError):
        raise usage.SourceError("FR24", "flight status unavailable") from None
    finally:
        usage.record("FR24", day=day, errors=failed, credits=credits)


def lookup(flight, day, airport, baseline=None):
    flight = tt.key(flight)
    if not re.fullmatch(r"[A-Z0-9]{2,3}[0-9]{1,4}[A-Z]?", flight):
        raise ValueError("Enter one confirmed flight number")
    zone = ZoneInfo(airport_config(airport)["timezone"])
    anchor = tt.local(baseline, airport) if baseline else None
    if anchor and anchor.date() != day:
        raise ValueError("Use the scheduled local arrival date for the baseline")
    token = os.getenv("FR24_API_TOKEN", "").strip().removeprefix("Bearer ")
    if not token or os.getenv("FR24_MODE") != "production":
        raise usage.SourceError("FR24", "live status is not configured")
    key = (flight, day, airport)
    with _lock:
        now = datetime.now(UTC)
        if abs((now.astimezone(zone).date() - day).days) > 1:
            raise usage.SourceError("FR24", "outside the live arrival window")
        for old in [k for k, item in _cache.items() if monotonic() >= item[0]]:
            del _cache[old]
        cached = key in _cache
        if not cached:
            _cache[key] = (monotonic() + 900, query(flight, day, airport, now, token))
        records = _cache[key][1]
    choices = []
    for state, time in records:
        delta = tt.minutes(anchor, time) if anchor else None
        # The scheduled date can differ from the actual date after midnight.
        if (anchor and abs(delta) < 720) or (not anchor and time.date() == day):
            choices.append((state, time, delta))
    if not choices:
        raise usage.SourceError("FR24", "no matching ETA or landing for this flight and date")
    state, time, delta = min(choices, key=lambda r: abs(r[2] or 0))
    source = "cached (Flightradar24, up to 15 min old)" if cached else "live (Flightradar24)"
    return dict(source=source, flight=flight, airport=airport, status=state,
                landing=time.isoformat(timespec="minutes"), timezone=zone.key, cached=cached,
                change_min=delta, changed_15_min=abs(delta) >= 15 if anchor else None)


def query(flight, day, airport, now, token):
    config = airport_config(airport)
    zone = ZoneInfo(config["timezone"])
    params = {"flights": flight, "limit": 4}
    records = []
    for state, path, field in [("in flight", "live/flight-positions/full", "eta"),
                               ("landed", "flight-summary/light", "datetime_landed")]:
        if state == "landed":
            start = datetime.combine(day, datetime.min.time(), zone).astimezone(UTC) - timedelta(hours=36)
            params.update(flight_datetime_from=start.strftime("%Y-%m-%dT%H:%M:%S"),
                          flight_datetime_to=now.strftime("%Y-%m-%dT%H:%M:%S"))
        for row in fetch(path, params, token):
            if tt.key(row.get("flight") or "") != flight:
                continue
            destination = (row.get("dest_iata_actual") or row.get("dest_icao_actual") or
                           row.get("dest_iata") or row.get("dest_icao"))
            if destination not in (airport, config["icao"]) or not row.get(field):
                continue
            try:
                local = instant(row[field]).astimezone(zone)
            except (ValueError, TypeError, AttributeError):
                raise usage.SourceError("FR24", "invalid landing timestamp") from None
            records.append((state, local.replace(second=0, microsecond=0)))
        if any(t.date() == day for _, t in records):
            break
    return records
