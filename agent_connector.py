"""
agent_connector.py: the door-to-door arrival agent as a connector (remote MCP server).

Anyone's Claude can add it as a custom connector and call these tools during a chat.
The traveller's own Claude does the talking (their plan, no model cost to us);
this server only runs the tools, with our TfL key kept here.

Tools
  check_passport   eGates or staffed desks for a nationality             air/arrival_check
  flight_info      terminal, usual landing time and days of a flight     air/long_haul_flights.csv
  plan_trip        landing -> border -> bags -> train -> exit, verdict   ground/ground_plan
  find_flights     every flight from a city, tested against the goal     air + ground
  station_help     exits, walk minutes, lifts or stairs in a station     ground/station_guide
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
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT / "air"), str(ROOT / "ground")]

import arrival_check as ac          # noqa: E402
import ground_plan as gp            # noqa: E402
import station_guide as sg          # noqa: E402
import tfl_api as tfl               # noqa: E402
from mcp.server.mcpserver import MCPServer                       # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError           # noqa: E402
from mcp.server.transport_security import TransportSecuritySettings  # noqa: E402

LATE_MARGIN_MIN = 15        # find_flights: assume each flight lands this much after its usual time
MAX_FLIGHTS_TESTED = 12     # find_flights: cap on TfL work per question
LONDON_AIRPORTS = {"LHR": "Heathrow", "LGW": "Gatwick"}

INSTRUCTIONS = """\
You help travellers landing at London Heathrow (LHR) or Gatwick (LGW) reach a goal on time
(a meeting, hotel, station). Always use these tools for times; never estimate times yourself.

Which tool:
- Landing details known (airport, terminal, landing time, destination) -> plan_trip.
- Only a flight number -> flight_info first (terminal, usual landing time), then plan_trip.
- "Which flight should I take / latest flight" -> find_flights (needs origin city and date).
- "Latest time I can land" -> plan_trip with arrive_by; read latest_landing.
- "Option B", "the other route" -> use the options from the last plan_trip result in this chat;
  call plan_trip again only if trip details changed.
- Exits, platforms, lifts, changing inside a station -> station_help.
- Delays or closures -> line_status.
- Nationality matters for the border queue: ask once if unknown, or plan without it and say so.

How to answer:
1. Verdict first, one line (make it / tight / late, with minutes to spare).
2. Then the steps with clock times, the exit to use at the last station, and one backup option.
3. Keep each number's label: live (TfL), model (border-queue model from OpenSky data),
   estimate (airside walking and bag times). Usual landing times are history, not a schedule.
4. Never invent platforms, exits, gates or times not in a tool result. If a tool fails, say so.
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
            for k in ("to_latlon", "to_naptan", "line_id"):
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
              passport: str = "", checked_bags: bool = False, step_free: bool = False) -> dict:
    """Door-to-door plan from landing to the destination, with a verdict against arrive_by.
    airport: LHR or LGW. terminal: T2-T5 (Heathrow) or N/S (Gatwick).
    landing: 'YYYY-MM-DD HH:MM' London time. destination: UK postcode, address or place name.
    arrive_by: 'HH:MM' on the landing day, or 'YYYY-MM-DD HH:MM'. passport: nationality (sets eGates/desks).
    Returns airside steps, options A/B/C (legs, fare, exit at the last station, slack),
    line_notes and latest_landing (latest landing that still reaches arrive_by)."""
    ap = _airport(airport)
    term = _terminal(ap, terminal)
    land = _when(landing)
    goal = _when(arrive_by, land.date()) if arrive_by else None
    if goal and goal < land:
        goal += timedelta(days=1)
    p = gp.plan(ap, term, land, destination, goal, passport or None, checked_bags, step_free)
    p["labels"] = {"live": "TfL journey planner", "model": "border queue model (OpenSky data)",
                   "estimate": "airside walking and bag times", "input": "from the traveller"}
    return _compact(p)


@server.tool()
@_clear_errors
def find_flights(origin: str, date: str, destination: str, arrive_by: str, passport: str = "",
                 checked_bags: bool = False, airport: str = "", step_free: bool = False,
                 late_margin_min: int = LATE_MARGIN_MIN) -> dict:
    """Test every long-haul flight from an origin city landing at Heathrow/Gatwick on a date against the goal.
    origin: city, airport name or code, e.g. 'Shanghai', 'PVG'. date: 'YYYY-MM-DD' landing day in London.
    arrive_by: 'HH:MM' on that day. airport: optional 'LHR' or 'LGW' filter.
    Each flight is tested as landing late_margin_min after its usual landing time (history, not a schedule).
    Returns flights sorted by landing time with door time and slack, plus latest_that_works."""
    day = datetime.strptime(date, "%Y-%m-%d").date()
    goal = _when(arrive_by, day)
    q = origin.strip().lower()
    lh = ac.data()["long_haul"]
    lh = lh[lh.minute.notna() & lh.days.map(lambda d: day.strftime("%a") in d)]
    if airport:
        lh = lh[lh.airport == _airport(airport)]
    rows = [r for r in lh.itertuples()
            if any(q and q in str(v).lower() for v in _origin_names(r.origin_icao).values())]
    if not rows:
        return {"origin": origin, "flights": [],
                "note": f"No flight from {origin!r} on {day:%a %d %b} in our long-haul list."}

    def test(r):
        land = datetime.combine(day, datetime.min.time()) + timedelta(minutes=int(r.minute) + late_margin_min)
        info = _flight_row(r)
        info["tested_landing"] = land.strftime("%H:%M")
        if land >= goal:
            return {**info, "verdict": "Lands after the goal time", "slack_min": None}
        try:
            p = gp.plan(r.airport, r.terminal, land, destination, goal, passport or None, checked_bags,
                        step_free, options=1, extras=False)
        except Exception as e:
            return {**info, "verdict": f"Could not plan ({type(e).__name__})", "slack_min": None}
        o = (p["options"] or [{}])[0]
        queue = next((s["minutes"] for s in p["airside"] if s["step"].startswith("Border queue")), None)
        return {**info, "border_queue_min": queue, "at_station": p.get("ready_at_station"),
                "door": o.get("arrive"), "slack_min": o.get("slack_min"), "verdict": p["verdict"],
                "route": " / ".join(l["line"] or l["mode"] for l in o.get("legs", []) if l["mode"] != "walking")}

    rows = sorted(rows, key=lambda r: r.minute)[:MAX_FLIGHTS_TESTED]
    ac.data(), gp.AIRSIDE                                      # load shared tables before threads start
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(test, rows))
    ok = [f for f in results if f.get("slack_min") is not None and f["slack_min"] >= 0]
    return {"origin": origin, "date": f"{day:%a %d %b %Y}", "arrive_by": f"{goal:%H:%M}",
            "late_margin_min": late_margin_min, "flights": results,
            "latest_that_works": max(ok, key=lambda f: f["tested_landing"]) if ok else None,
            "note": "Usual landing times come from OpenSky history, not airline schedules; "
                    "confirm the flight exists on this date before booking."}


@server.tool()
@_clear_errors
def station_help(station: str, from_place: str = "", to_place: str = "", step_free: bool = False) -> dict:
    """Inside one station: exits from each platform with walk minutes, or the walk between two places.
    station: name, e.g. 'London Bridge'. from_place/to_place: TfL area codes from an earlier result
    (e.g. 'JubWB', 'RPL23', 'A-DUK') or words like 'Jubilee westbound'. step_free avoids stairs/escalators."""
    res = tfl.stop_search(station, modes=["tube", "elizabeth-line", "national-rail", "overground", "dlr"])
    matches = res.get("matches", [])
    if not matches:
        return {"station": station, "note": "Station not found"}
    sid = matches[0]["id"]
    if from_place and to_place:
        walk = sg.walk_between(sid, from_place, to_place, step_free)
        return {"station": matches[0]["name"], "walk": walk or "No route found"
                + (" without stairs or escalators" if step_free else "")}
    plats = sg.guide(sid, step_free)
    for p in plats:
        for e in p["exits"]:
            e.pop("lat", None), e.pop("lon", None), e.pop("area_gid", None)
        p["exits"] = p["exits"][:4]
    return {"station": matches[0]["name"], "platforms": plats,
            "source": "TfL Stop Structure (station layout); walk times are TfL's figures"}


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
    from starlette.responses import JSONResponse

    # Plain JSON replies, no sessions: works behind proxies that do not pass streaming (SSE),
    # such as Cloudflare quick tunnels. Every tool here answers in one reply, so nothing is lost.
    app = server.streamable_http_app(
        json_response=True, stateless_http=True,
        transport_security=TransportSecuritySettings(allowed_hosts=_hosts(), allowed_origins=["https://claude.ai"]))
    key = os.environ.get("CONNECTOR_KEY") or tfl._read_env("CONNECTOR_KEY")
    if key:
        async def check(request, call_next):
            if request.headers.get("authorization", "") != f"Bearer {key}":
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
