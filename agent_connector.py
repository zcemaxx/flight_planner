"""
agent_connector.py: the door-to-door arrival agent as a connector (remote MCP server).

Anyone's Claude can add it as a custom connector and call these tools during a chat.
The traveller's own Claude does the talking (their plan, no model cost to us);
this server only runs the tools, with our TfL key kept here.

Tools
  check_passport   eGates or staffed desks for a nationality             air/arrival_check
  flight_info      terminal, usual landing time and days of a flight     air/long_haul_flights.csv
  plan_trip        landing -> border -> bags -> train -> door, verdict   ground/ground_plan
  find_flights     every flight from a city, tested against the goal     air + ground
  line_status      delays and planned works on lines for a date          ground/tfl_api

Run
  python agent_connector.py                   http://127.0.0.1:8000/mcp  (local test)
  python agent_connector.py --stdio           for Claude Desktop's local config / MCP Inspector
Public use: put it behind HTTPS on port 443 (a host such as Render, or a tunnel), and set in .env
  CONNECTOR_PUBLIC_HOST=your-host.example.com   the public host name (else requests are refused)
  CONNECTOR_KEY=some-long-random-text           optional: Claude must send it as a Bearer token
"""
import os
import re
import sys
import functools
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT / "air"), str(ROOT / "ground")]

import arrival_check as ac          # noqa: E402
import ground_plan as gp            # noqa: E402
import tfl_api as tfl               # noqa: E402
from mcp.server.mcpserver import MCPServer                       # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError           # noqa: E402
from mcp.server.transport_security import TransportSecuritySettings  # noqa: E402

LATE_MARGIN_MIN = 15        # find_flights: assume each flight lands this much after its usual time
MAX_FLIGHTS_TESTED = 20     # find_flights: cap on TfL work per question
# Connections: minutes between the first leg landing at the hub and the London flight leaving it
CONNECTION_WINDOW = {"normal": (45, 240),          # business travel, staying airside
                     "long": (240, 1440)}          # long layover: leaving the airport, visiting the city
MIN_CONNECTION_BY_HUB = {}                         # e.g. {"OMDB": 60} if a hub needs more than 45 min
TAXI_OUT_MIN = 15                                  # gate to take-off: OpenSky sees take-off, tickets show the gate
TRUST_FLIGHT_TIME = 0.75                           # use OpenSky flight time only if take-off seen this often
LONDON_AIRPORTS = {"LHR": "Heathrow", "LGW": "Gatwick"}

INSTRUCTIONS = """\
You help travellers landing at London Heathrow (LHR) or Gatwick (LGW) reach a goal on time
(a meeting, hotel, station). Always use these tools for times; never estimate times yourself.

Which tool:
- Landing details known (airport, terminal, landing time, destination) -> plan_trip.
- Only a flight number -> flight_info first (terminal, usual landing time), then plan_trip.
- "Which flight should I take / latest flight" -> find_flights (needs origin city and date).
  If the traveller is open to connecting flights, or direct flights are few or miss the goal,
  call find_flights with via, e.g. ["Dubai", "Doha", "Abu Dhabi"], or the hubs the traveller names.
  Connections are paired for 45 min to 4 h at the hub. Set long_layover only if the traveller wants
  to leave the airport or visit the city. If no_first_leg_data_for lists a hub, say our data has
  no flight from the origin to that hub.
- After showing flight options, look up the scheduled departure of each flight you recommend
  with web search (for a connection, both legs). Give each departure in the origin's local time
  with its date. A departure between 00:00 and 05:59 belongs to the night before: say which
  evening to go to the airport. If you cannot search, say that departure times were not checked.
- "Latest time I can land" -> plan_trip with arrive_by; read latest_landing.
- "Option B", "the other route" -> use the options from the last plan_trip result in this chat;
  call plan_trip again only if trip details changed.
- Delays or closures -> line_status.
- What-ifs ("if the queue is 45 min", "if I land 30 min late") -> call plan_trip again with
  border_queue_min or a later landing; do not work out new times yourself.
- Nationality matters for the border queue: ask once if unknown, or plan without it and say so.

How to answer:
1. Verdict first, one line (make it / tight / late, with minutes to spare).
2. Then the steps with clock times, the station to get off at (get_off_at), and one backup option.
3. Keep each number's label: live (TfL), model (border-queue model from OpenSky data),
   estimate (airside walking and bag times). Usual landing times are history, not a schedule.
4. Never invent platforms, exits, gates or times not in a tool result. If a tool fails, say so.
   Do not name station exits or entrances: give the station to get off at and the walk time.
   If destination_matched is set, say which place TfL matched.
5. If a required detail is missing, ask one short question.
"""


def _hosts():
    hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
    public = os.environ.get("CONNECTOR_PUBLIC_HOST") or tfl._read_env("CONNECTOR_PUBLIC_HOST")
    if public:
        hosts += [public, f"{public}:*"]
    return hosts


server = MCPServer(
    name="door-to-door-arrival",
    title="Door-to-door arrival planner (London Heathrow & Gatwick)",
    instructions=INSTRUCTIONS,
)


# ---------------------------------------------------------------- helpers
def _airport(text):
    t = str(text or "").strip().upper()
    if t in LONDON_AIRPORTS:
        return t
    for code, name in LONDON_AIRPORTS.items():
        if name.upper() in t:
            return code
    raise ToolError(f"Airport must be Heathrow (LHR) or Gatwick (LGW), got {text!r}")


def _terminal(airport, text):
    t = str(text or "").strip().upper().replace("TERMINAL", "").strip()
    if airport == "LGW":
        t = {"NORTH": "N", "SOUTH": "S"}.get(t, t[:1])
    else:
        t = t if t.startswith("T") else f"T{t}"
    if (airport, t) not in gp.AIRSIDE.index:
        raise ToolError(f"Unknown terminal {text!r} at {airport}")
    return t


def _when(text, base_date=None):
    """'2026-12-10 07:05', '2026-12-10T07:05', or 'HH:MM' on base_date."""
    s = str(text).strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%d/%m/%Y %H:%M"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            pass
    if base_date and re.fullmatch(r"\d{1,2}:\d{2}", s):
        return datetime.combine(base_date, datetime.strptime(s, "%H:%M").time())
    raise ToolError(f"Use 'YYYY-MM-DD HH:MM' (London time), got {text!r}")


def _compact(plan):
    """Drop internal fields Claude does not need."""
    for o in plan.get("options", []):
        for leg in o["legs"]:
            for k in ("line_id",):
                leg.pop(k, None)
    return plan


_AIRPORTS = None


def _origin_names(icao):
    """City, IATA and airport name for an origin ICAO code (airportsdata package)."""
    global _AIRPORTS
    if _AIRPORTS is None:
        try:
            import airportsdata
            _AIRPORTS = airportsdata.load()
        except ImportError:
            _AIRPORTS = {}
    a = _AIRPORTS.get(icao, {})
    return {"icao": icao, "iata": a.get("iata", ""), "city": a.get("city", ""), "name": a.get("name", "")}


def _tz(icao):
    _origin_names(icao)                                  # loads the airport table
    return _AIRPORTS.get(icao, {}).get("tz")


def _plain(text):
    """Lower case without accents, so 'Male' finds 'Malé' and 'Sao Paulo' finds 'São Paulo'."""
    return "".join(c for c in unicodedata.normalize("NFKD", str(text)) if not unicodedata.combining(c)).lower()


def _matches(icao, place):
    p = _plain((place or "").strip())
    return bool(p) and any(p in _plain(v) for v in _origin_names(icao).values())


def _hub_departure(r, landing_london):
    """When a London flight leaves its hub (hub local time): landing minus typical flight time from OpenSky."""
    if not (r.flight_min == r.flight_min and r.departure_seen_share >= TRUST_FLIGHT_TIME and _tz(r.origin_icao)):
        return None
    land_utc = landing_london.replace(tzinfo=ZoneInfo("Europe/London")).astimezone(timezone.utc)
    return (land_utc - timedelta(minutes=float(r.flight_min) + TAXI_OUT_MIN)).astimezone(ZoneInfo(_tz(r.origin_icao)))


def _first_legs(origin, hub_icao):
    """Flights from origin landing at hub_icao. Rows in long_haul_flights.csv with destination_icao =
    the hub come first (you checked them); then OpenSky's hub_arrivals.csv for flights not listed there."""
    legs, seen = [], set()
    raw = ac._read("long_haul_flights.csv")
    if "destination_icao" in raw.columns:
        for r in raw.itertuples():
            if r.destination_icao.strip().upper() == hub_icao and _matches(r.origin_icao, origin):
                seen.add((r.callsign or r.flight_number).upper())
                if any(l["flight"] == (r.flight_number or r.callsign) for l in legs):
                    continue                                       # one flight, two callsigns: list it once
                per_week = pd.to_numeric(r.flights_per_week, errors="coerce")
                daily = per_week != per_week or per_week >= 7          # blank counts as daily
                legs.append({"flight": r.flight_number or r.callsign, "origin_icao": r.origin_icao,
                             "arrives": r.typical_arrival_local, "days": set(ac.WEEKDAYS) if daily else None,
                             "source": "long_haul_flights.csv"})
                seen.add((r.callsign or r.flight_number).upper())
    ha = ac._read("hub_arrivals.csv")
    for r in ha.itertuples() if not ha.empty else []:
        if (r.hub_icao == hub_icao and r.origin_icao and _matches(r.origin_icao, origin)
                and r.callsign.upper() not in seen):
            legs.append({"flight": r.callsign, "origin_icao": r.origin_icao, "arrives": r.typical_arrival_local,
                         "days": set(r.days_seen.split()), "source": "OpenSky (callsign)"})
    return [l for l in legs if re.fullmatch(r"\d{1,2}:\d{2}", l["arrives"] or "")]


def _flight_row(r, date=None):
    o = _origin_names(r.origin_icao)
    out = {"flight": r.flight_number, "callsign": r.callsign, "from": f"{o['city']} ({o['iata'] or o['icao']})",
           "airport": r.airport, "terminal": r.terminal, "usual_landing": r.typical_arrival_local,
           "aircraft": r.aircraft, "days": [d for d in ac.WEEKDAYS if d in r.days]}
    if date:
        out["flies_that_day"] = date.strftime("%a") in r.days
    return out


def _clear_errors(fn):
    """Turn input and TfL errors into ToolError, so Claude sees the reason (other errors stay generic)."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ToolError:
            raise
        except tfl.TfLError as e:
            raise ToolError(f"TfL request failed ({e.status}). Try again shortly or check the inputs.") from e
        except ValueError as e:
            raise ToolError(str(e)) from e
    return wrapper


# ---------------------------------------------------------------- tools
@server.tool()
@_clear_errors
def check_passport(nationality: str) -> dict:
    """Which UK border queue a traveller uses: eGates or staffed desks.
    nationality: country or nationality in any common form, e.g. 'Chinese', 'UK', 'Hong Kong'."""
    return ac.egate_check(nationality, entering="United Kingdom")


@server.tool()
@_clear_errors
def flight_info(flight_number: str, date: str = "") -> dict:
    """Terminal, usual landing time (from OpenSky history, not a schedule), origin and the weekdays
    a long-haul flight lands at Heathrow or Gatwick. date 'YYYY-MM-DD' (optional) checks it flies that day."""
    d = datetime.strptime(date, "%Y-%m-%d").date() if date else None
    lh = ac.data()["long_haul"]
    rows = lh[lh.key == ac._flight_key(flight_number)]
    if rows.empty:
        for ap in LONDON_AIRPORTS:
            t = ac.find_terminal(flight_number, ap)
            if t:
                return {"flight": flight_number, "airport": ap, "terminal": t, "usual_landing": None,
                        "note": "Not in our long-haul list: terminal from the airline's usual terminal; "
                                "ask the traveller for the landing time."}
        return {"flight": flight_number, "note": "Not found. Ask the traveller for airport, terminal and landing time."}
    return {"matches": [_flight_row(r, d) for r in rows.itertuples()]}


@server.tool()
@_clear_errors
def plan_trip(airport: str, terminal: str, landing: str, destination: str, arrive_by: str = "",
              passport: str = "", checked_bags: bool = False, step_free: bool = False,
              border_queue_min: int | None = None) -> dict:
    """Door-to-door plan from landing to the destination, with a verdict against arrive_by.
    airport: LHR or LGW. terminal: T2-T5 (Heathrow) or N/S (Gatwick).
    landing: 'YYYY-MM-DD HH:MM' London time. destination: UK postcode, address or place name.
    arrive_by: 'HH:MM' on the landing day, or 'YYYY-MM-DD HH:MM'. passport: nationality (sets eGates/desks).
    border_queue_min: optional what-if that replaces the queue model, e.g. 45 for "what if the queue is 45 min".
    A UK postcode is the most reliable destination; for a place name, destination_matched says what TfL used.
    Returns airside steps, options A/B/C (legs, fare, station to get off at, slack),
    line_notes and latest_landing (latest landing that still reaches arrive_by)."""
    ap = _airport(airport)
    term = _terminal(ap, terminal)
    land = _when(landing)
    goal = _when(arrive_by, land.date()) if arrive_by else None
    if goal and goal < land:
        goal += timedelta(days=1)
    p = gp.plan(ap, term, land, destination, goal, passport or None, checked_bags, step_free,
                queue_min=border_queue_min)
    p["labels"] = {"live": "TfL journey planner", "model": "border queue model (OpenSky data)",
                   "estimate": "airside walking and bag times", "input": "from the traveller"}
    return _compact(p)


@server.tool()
@_clear_errors
def find_flights(origin: str, date: str, destination: str, arrive_by: str, passport: str = "",
                 checked_bags: bool = False, airport: str = "", step_free: bool = False,
                 late_margin_min: int = LATE_MARGIN_MIN, via: list[str] | None = None,
                 long_layover: bool = False) -> dict:
    """Test flights from an origin city to Heathrow/Gatwick on a date against the goal: direct flights,
    and with via (hub cities, e.g. ["Dubai", "Doha"]) connections through those hubs.
    origin: city, airport name or code, e.g. 'Shanghai', 'PVG'. date: 'YYYY-MM-DD' landing day in London.
    arrive_by: 'HH:MM' on that day. airport: optional 'LHR' or 'LGW' filter.
    Connections pair a first leg landing at the hub with a London flight leaving 45 min to 4 h later;
    long_layover=True (only if the traveller wants to leave the airport) uses 4 to 24 h instead.
    Each London flight is tested as landing late_margin_min after its usual time (history, not a schedule).
    Returns options sorted by London landing with door time and slack, plus latest_that_works."""
    day = datetime.strptime(date, "%Y-%m-%d").date()
    goal = _when(arrive_by, day)
    window = CONNECTION_WINDOW["long" if long_layover else "normal"]
    lh = ac.data()["long_haul"]
    lh = lh[lh.minute.notna() & lh.days.map(lambda d: day.strftime("%a") in d)]
    if airport:
        lh = lh[lh.airport == _airport(airport)]

    # (London flight, connection details or None)
    items = [(r, None) for r in lh.itertuples() if _matches(r.origin_icao, origin)]
    no_first_leg, no_hub_time = [], []
    for hub in via or []:
        london = [r for r in lh.itertuples() if _matches(r.origin_icao, hub) and not _matches(r.origin_icao, origin)]
        for hub_icao in sorted({r.origin_icao for r in london}):
            firsts = _first_legs(origin, hub_icao)
            if not firsts:
                no_first_leg.append(_origin_names(hub_icao)["city"] or hub_icao)
                continue
            lo = MIN_CONNECTION_BY_HUB.get(hub_icao, window[0]) if not long_layover else window[0]
            for r in (x for x in london if x.origin_icao == hub_icao):
                land = datetime.combine(day, datetime.min.time()) + timedelta(minutes=int(r.minute))
                dep = _hub_departure(r, land)
                if dep is None:
                    no_hub_time.append(r.flight_number)
                    continue
                for f in firsts:
                    h, m = (int(x) for x in f["arrives"].split(":"))
                    for back in (0, 1):
                        arr = (dep - timedelta(days=back)).replace(hour=h, minute=m, second=0, microsecond=0)
                        gap = (dep - arr).total_seconds() / 60
                        if lo <= gap <= window[1] and (f["days"] is None or arr.strftime("%a") in f["days"]):
                            items.append((r, {"hub": _origin_names(hub_icao)["city"] or hub_icao,
                                              "first_leg": f["flight"], "first_leg_from": origin,
                                              "first_leg_lands_hub": f"{arr:%a %d %b %H:%M} (hub time)",
                                              "first_leg_days": "check the day" if f["days"] is None else "flies that day",
                                              "first_leg_source": f["source"],
                                              "london_flight_leaves_hub": f"{dep:%a %d %b %H:%M} (hub time, estimated)",
                                              "connection_min": round(gap)}))
    if not items:
        return {"origin": origin, "via": via or [], "flights": [],
                "note": f"No flight from {origin!r}" + (f" or connection via {', '.join(via)}" if via else "")
                        + f" landing on {day:%a %d %b} in our data.",
                "no_first_leg_data_for": no_first_leg}

    plans = {}                                   # one door-to-door test per London flight

    def test(r):
        land = datetime.combine(day, datetime.min.time()) + timedelta(minutes=int(r.minute) + late_margin_min)
        if land >= goal:
            return {"tested_landing": land.strftime("%H:%M"), "verdict": "Lands after the goal time", "slack_min": None}
        try:
            p = gp.plan(r.airport, r.terminal, land, destination, goal, passport or None, checked_bags,
                        step_free, options=1, extras=False)
        except Exception as e:
            return {"tested_landing": land.strftime("%H:%M"), "verdict": f"Could not plan ({type(e).__name__})",
                    "slack_min": None}
        o = (p["options"] or [{}])[0]
        return {"tested_landing": land.strftime("%H:%M"),
                "border_queue_min": next((s["minutes"] for s in p["airside"] if s["step"].startswith("Border queue")), None),
                "at_station": p.get("ready_at_station"), "door": o.get("arrive"), "slack_min": o.get("slack_min"),
                "get_off_at": o.get("get_off_at"), "verdict": p["verdict"],
                "route": " / ".join(l["line"] or l["mode"] for l in o.get("legs", []) if l["mode"] != "walking")}

    london = sorted({r.Index: r for r, _ in items}.values(), key=lambda r: r.minute)[:MAX_FLIGHTS_TESTED]
    ac.data(), gp.AIRSIDE                                      # load shared tables before threads start
    with ThreadPoolExecutor(max_workers=4) as pool:
        for r, res in zip(london, pool.map(test, london)):
            plans[r.Index] = res
    results = []
    for r, conn in items:
        if r.Index not in plans or (conn and plans[r.Index].get("slack_min") is None):
            continue                                 # connections landing after the goal add only noise
        row = {**_flight_row(r), **plans[r.Index], "type": "direct" if conn is None else f"connection via {conn['hub']}"}
        if conn:
            row["connection"] = conn
            if long_layover:
                row["connection"]["note"] = (f"Leaving the airport means passing {conn['hub']} immigration: "
                                             f"check entry rules for the traveller's passport.")
        results.append(row)
    results.sort(key=lambda f: f["tested_landing"])
    ok = [f for f in results if f.get("slack_min") is not None and f["slack_min"] >= 0]
    return {"origin": origin, "via": via or [], "date": f"{day:%a %d %b %Y}", "arrive_by": f"{goal:%H:%M}",
            "late_margin_min": late_margin_min, "connection_window_min": list(window), "flights": results,
            "counts": {"direct": sum(f["type"] == "direct" for f in results),
                       "connections": sum(f["type"] != "direct" for f in results)},
            "latest_that_works": max(ok, key=lambda f: f["tested_landing"]) if ok else None,
            "no_first_leg_data_for": no_first_leg,
            "note": "Usual times come from OpenSky history, not airline schedules; hub departure times are estimated "
                    "from typical flight times. Confirm both flights exist on these dates before booking."}


@server.tool()
@_clear_errors
def line_status(lines: list[str], date: str = "") -> dict:
    """Status of lines now, or planned works on a date 'YYYY-MM-DD'.
    lines: names like 'Jubilee', 'Elizabeth line', 'Piccadilly'."""
    out = []
    for name in lines:
        lid = re.sub(r"\s*line$", "", name.strip().lower()).replace(" & ", "-").replace(" ", "-")
        try:
            if date:
                nxt = (datetime.strptime(date, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
                rows = tfl.line_status([lid], start=date, end=nxt)
            else:
                rows = tfl.line_status([lid])
        except Exception as e:
            out.append({"line": name, "status": f"No TfL status ({getattr(e, 'status', type(e).__name__)})"})
            continue
        for r in rows:
            for s in r.get("lineStatuses", []):
                out.append({"line": r["name"], "status": s.get("statusSeverityDescription"),
                            "reason": s.get("reason")})
    return {"date": date or "now", "lines": out}


# ---------------------------------------------------------------- run
def http_app():
    """Starlette app for streamable HTTP, with host checks and an optional Bearer key."""
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.responses import JSONResponse, PlainTextResponse

    # Plain JSON replies, no sessions: works behind proxies that do not pass streaming (SSE),
    # such as Cloudflare quick tunnels. Every tool here answers in one reply, so nothing is lost.
    app = server.streamable_http_app(
        json_response=True, stateless_http=True,
        transport_security=TransportSecuritySettings(allowed_hosts=_hosts(), allowed_origins=["https://claude.ai"]))
    # For an uptime pinger: a request every 10 min keeps a free Render server from going to sleep
    app.add_route("/health", lambda request: PlainTextResponse("ok"), methods=["GET", "HEAD"])
    key = os.environ.get("CONNECTOR_KEY") or tfl._read_env("CONNECTOR_KEY")
    if key:
        async def check(request, call_next):
            if request.url.path != "/health" and request.headers.get("authorization", "") != f"Bearer {key}":
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            return await call_next(request)
        app.add_middleware(BaseHTTPMiddleware, dispatch=check)
    return app


if __name__ == "__main__":
    if "--stdio" in sys.argv:
        server.run("stdio")
    else:
        import uvicorn
        port = int(os.environ.get("PORT", 8000))         # hosts like Render set PORT
        host = "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1"
        uvicorn.run(http_app(), host=host, port=port)
