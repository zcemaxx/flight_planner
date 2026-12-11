"""
tfl_api.py: one client for the two TfL APIs the ground-transfer agent uses.

1. Unified API (api.tfl.gov.uk), JSON
     journey()           Journey Planner: routes, times, fares (live for Tube, Elizabeth line,
                         Overground, National Rail, bus)
     line_status()       delays and planned works, now or for a date
     stop_search()       find a station by name
     stop_point()        station details, ICS code, entrances with lat/lon
     stop_disruptions()  station disruptions, e.g. lifts out of service
     arrivals()          live departures (not National Rail)

2. Stop Structure (JP live, /jp_public/api10/XML_STOPSTRUCTURE_REQUEST), XML
     stop_structure()    station layout: entrances, platforms, ticket halls and the walks
                         between them (minutes, stairs / lift / escalator); read by station_guide.py

Keys (free "500 Requests per min" product), read from the environment or .env:
  TFL_APP_KEY     primary key
  TFL_APP_KEY_2   secondary key, used only if the primary is rejected (401/403)
With no key the Unified API still runs on the anonymous tier (50 requests/min),
but Stop Structure needs a key.

Every call goes through:
  1. a disk cache (data that rarely changes is not fetched twice)
  2. a rate limiter (kept below TfL's limit for the tier in use)
  3. one retry with back-off on 429 / 5xx
"""
import hashlib
import json
import os
import time
from collections import deque
from pathlib import Path
from urllib.parse import quote

import requests

BASE = "https://api.tfl.gov.uk"
STOP_STRUCTURE_URL = BASE + "/jp_public/api10/XML_STOPSTRUCTURE_REQUEST"
CACHE_DIR = Path(__file__).with_name("tfl_cache")
TIMEOUT_S = 20

# Seconds to keep each kind of answer
TTL = {
    "journey": 120,              # journeys change with live running
    "status": 120,               # line status and disruptions
    "arrivals": 30,              # live departures
    "stoppoint": 7 * 86400,      # station names and IDs barely change
    "structure": 30 * 86400,     # station layouts change very rarely
}


def _read_env(name):
    if os.environ.get(name):
        return os.environ[name].strip()
    for env in (Path.cwd() / ".env", Path(__file__).resolve().parent.parent / ".env"):
        if env.exists():
            for line in env.read_text().splitlines():
                if line.startswith(name + "="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'") or None
    return None


KEYS = [k for k in (_read_env("TFL_APP_KEY"), _read_env("TFL_APP_KEY_2")) if k]
MAX_PER_MIN = 450 if KEYS else 45      # TfL limits: 500 with key, 50 without
_key_index = 0
_calls = deque()                       # times of recent requests


def _wait_for_slot():
    """Sliding 60-second window: wait until a request is allowed."""
    while True:
        now = time.monotonic()
        while _calls and now - _calls[0] > 60:
            _calls.popleft()
        if len(_calls) < MAX_PER_MIN:
            _calls.append(now)
            return
        time.sleep(60 - (now - _calls[0]) + 0.1)


def _cache_path(url, params, ext):
    raw = url + "?" + json.dumps(params, sort_keys=True)
    return CACHE_DIR / (hashlib.sha1(raw.encode()).hexdigest() + ext)


def _request(url, params):
    """Send with the current key; switch to the secondary key once if rejected."""
    global _key_index
    for attempt in range(3):
        send = dict(params)
        if KEYS:
            send["app_key"] = KEYS[_key_index]
        _wait_for_slot()
        r = requests.get(url, params=send, timeout=TIMEOUT_S)
        if r.status_code in (401, 403) and _key_index + 1 < len(KEYS):
            _key_index += 1
            continue
        if r.status_code in (429, 500, 502, 503, 504) and attempt == 0:
            time.sleep(5)
            continue
        return r
    return r


def get(path, params=None, kind="journey"):
    """GET a Unified API path. Returns parsed JSON (dict or list)."""
    params = {k: v for k, v in (params or {}).items() if v not in (None, "", [])}
    cache = _cache_path(BASE + path, params, ".json")
    if cache.exists() and time.time() - cache.stat().st_mtime < TTL[kind]:
        return json.loads(cache.read_text())
    r = _request(BASE + path, params)
    # 300 = Journey Planner could not match a place name; the body lists the options
    if r.status_code not in (200, 300):
        raise TfLError(r.status_code, r.text[:300], path)
    data = r.json()
    CACHE_DIR.mkdir(exist_ok=True)
    cache.write_text(json.dumps(data))
    return data


class TfLError(Exception):
    def __init__(self, status, body, path):
        super().__init__(f"TfL {status} on {path}: {body}")
        self.status = status


# ---------- endpoints the agent uses ----------

def journey(origin, destination, date=None, time_hhmm=None, time_is="Arriving",
            modes=None, accessibility=None, walking_speed="average",
            journey_preference="LeastTime", national_search=True):
    """Journey Planner. origin/destination: lat,lon, postcode, NaPTAN id, ICS code or text.
    date 'YYYYMMDD', time_hhmm 'HHMM'. accessibility e.g. 'noSolidStairs,noEscalators'."""
    path = f"/Journey/JourneyResults/{quote(str(origin))}/to/{quote(str(destination))}"
    return get(path, {
        "date": date, "time": time_hhmm, "timeIs": time_is,
        "mode": ",".join(modes) if modes else None,
        "accessibilityPreference": accessibility,
        "walkingSpeed": walking_speed,
        "journeyPreference": journey_preference,
        "nationalSearch": "true" if national_search else None,
    }, kind="journey")


def line_status(line_ids=None, modes=None, start=None, end=None):
    """Status now, or for a date range (start/end 'YYYY-MM-DD') to catch planned works."""
    if line_ids:
        path = f"/Line/{','.join(line_ids)}/Status"
    else:
        path = f"/Line/Mode/{','.join(modes or ['tube', 'elizabeth-line', 'national-rail'])}/Status"
    if start and end:
        path += f"/{start}/to/{end}"
    return get(path, {"detail": "true"}, kind="status")


def stop_search(query, modes=None):
    """Find stations by name, e.g. 'London Bridge'."""
    return get(f"/StopPoint/Search/{quote(query)}",
               {"modes": ",".join(modes) if modes else None}, kind="stoppoint")


def stop_point(stop_id):
    """Station details: lines, child stops, facilities, lat/lon."""
    return get(f"/StopPoint/{quote(stop_id)}", kind="stoppoint")


def stop_disruptions(stop_ids):
    """Station disruptions, including lifts out of service."""
    return get(f"/StopPoint/{','.join(stop_ids)}/Disruption", kind="status")


def arrivals(stop_id):
    """Live departures (Tube, Elizabeth line, Overground). Empty for National Rail."""
    return get(f"/StopPoint/{quote(stop_id)}/Arrivals", kind="arrivals")


def stop_structure(stop_id):
    """Station layout (entrances, platforms, walks between them) as raw XML text.
    stop_id: ICS code (e.g. 1000139) or NaPTAN id (e.g. 940GZZLULNB). Needs a key.
    NaPTAN ids are turned into ICS codes first: for interchange stations such as
    London Bridge the NaPTAN id returns an empty layout, the ICS code the full one.
    Step-free filtering is done later, on the footpath types (STAIRS, ELEVATOR, ...)."""
    if not KEYS:
        raise TfLError(401, "Stop Structure needs TFL_APP_KEY", "XML_STOPSTRUCTURE_REQUEST")
    if not str(stop_id).isdigit():
        stop_id = stop_point(stop_id).get("icsCode") or stop_id
    params = {"sSStopNr": stop_id, "coordOutputFormat": "WGS84[DD.DDDDD]",
              "sSInclSL": 1, "sSInclSP": 1}     # include serving lines and platforms
    cache = _cache_path(STOP_STRUCTURE_URL, params, ".xml")
    if cache.exists() and time.time() - cache.stat().st_mtime < TTL["structure"]:
        return cache.read_text()
    r = _request(STOP_STRUCTURE_URL, params)
    if r.status_code != 200:
        raise TfLError(r.status_code, r.text[:300], "XML_STOPSTRUCTURE_REQUEST")
    CACHE_DIR.mkdir(exist_ok=True)
    cache.write_text(r.text)
    return r.text


if __name__ == "__main__":
    # Quick live check, about 4 requests:  python tfl_api.py
    print("keys:", len(KEYS), "| limit used:", MAX_PER_MIN, "per min")
    for s in line_status(["piccadilly", "elizabeth"]):
        print(s["name"], "-", s["lineStatuses"][0]["statusSeverityDescription"])
    j = journey("51.4710,-0.4543", "SE1 9RA", time_is="Departing")   # Heathrow T2/3 to London Bridge
    best = min(j["journeys"], key=lambda x: x["duration"])
    print("Heathrow T2/3 to SE1 9RA:", best["duration"], "min via",
          " / ".join(l["instruction"]["summary"] for l in best["legs"]))
    if KEYS:
        xml = stop_structure("940GZZLULNB")                            # London Bridge
        print("Stop Structure London Bridge:", xml.count("<stopArea "), "areas,",
              xml.count("<footpathInfo"), "footpaths")
        Path("stop_structure_london_bridge.xml").write_text(xml, encoding="utf-8")
        print("saved stop_structure_london_bridge.xml")
