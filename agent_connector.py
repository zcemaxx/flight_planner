"""
agent_connector.py: the door-to-door arrival agent as a connector (remote MCP server).

ChatGPT or Claude orchestrates tools. The connector keeps provider credentials server-side.

Tools
  check_passport   eGates or staffed desks for a nationality             air/arrival_check
  flight_info      FR24 observed landings or supplied scheduled legs
  plan_trip        landing -> border -> bags -> train -> door, verdict   ground/ground_plan
  find_flights     scheduled flights tested against the deadline     air + ground
  compare_itineraries  compare supplied schedules and fares against a deadline
  predict_pickup   pre-exit and optional meeting-point estimates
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
from datetime import datetime, timedelta, timezone
from pathlib import Path

from air import timetable as tt
from pydantic import BaseModel, Field, ConfigDict

ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT / "air"), str(ROOT / "ground")]

import arrival_check as ac          # noqa: E402
import ground_plan as gp            # noqa: E402
import tfl_api as tfl               # noqa: E402
from mcp.server.mcpserver import MCPServer                       # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError           # noqa: E402
from mcp.server.transport_security import TransportSecuritySettings  # noqa: E402

LATE_MARGIN_MIN = 15
MAX_FLIGHTS_TESTED = 20
LONDON_AIRPORTS = {"LHR": "Heathrow", "LGW": "Gatwick"}

INSTRUCTIONS = """\
You help travellers landing at London Heathrow (LHR) or Gatwick (LGW) reach a goal on time
(a meeting, hotel, station). Always use these tools for times; never estimate times yourself.

Which tool:
- With a supplied schedule or travel-search results, use compare_itineraries for prices,
  checked connections and deadline ranking. Never infer live availability from OpenSky.
- For chauffeur or arrivals-hall timing use predict_pickup. Ask for the walk to the meeting point.
- This is a planning estimate. Never claim a visa, connection or on-time probability is verified.
- Check the trip date, local departure limit, nationality, luggage, and any overnight date change.
- Landing details known (airport, terminal, landing time, destination) -> plan_trip.
- Only a flight number -> flight_info with arrival date. If missing, ask for the ticket.
- For flight searches, first obtain dated airline or travel-search schedules. Pass all
  scheduled legs to find_flights and name the via hubs. Use FR24 observations only for past landings.
  Never invent schedules or infer them from tracking. Report missing data clearly.
- Normal search includes 35–250 min and long search 230–1450 min. Check short transfers,
  actual minimum connection rules and permission to leave the airport separately.
- Use the origin local departure date and London arrival date even across midnight.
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
   estimate (airside walking and bag times). Label schedule sources and distinguish assumed margins from historical delays.
4. Never invent platforms, exits, gates or times not in a tool result. If a tool fails, say so.
   Do not name station exits or entrances: give the station to get off at and the walk time.
   If destination_matched is set, show the match and clarify ambiguous alternatives before relying on it.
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
        t = {"NORTH": "N", "SOUTH": "S"}.get(t, t)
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
def flight_info(flight_number: str, date: str = "", scheduled_legs: list[tt.Leg] | None = None) -> dict:
    """Look up FR24 landings or supplied schedules by local arrival date. Sandbox is test only."""
    day = datetime.strptime(date, "%Y-%m-%d").date() if date else None
    if not flight_number.strip():
        raise ValueError("Supply a flight number")
    if scheduled_legs is None:
        return tt.observations(flight_number, day)
    rows = [leg.model_dump() for leg in tt.schedules(scheduled_legs)
            if tt.key(leg.flight) == tt.key(flight_number) and (not day or leg.arrival.date() == day)]
    return {"matches":rows, "note":"Verify current availability." if rows else
            "No dated schedule here. Supply the ticket or airline schedule."}


@server.tool()
@_clear_errors
def plan_trip(airport: str, terminal: str, landing: str, destination: str, arrive_by: str = "",
              passport: str = "", checked_bags: bool = False, step_free: bool = False,
              border_queue_min: int | None = None, buffer_min: int = 15) -> dict:
    """Door-to-door plan from landing to the destination, with a verdict against arrive_by.
    airport: LHR or LGW. terminal: T2-T5 (Heathrow) or N/S (Gatwick).
    landing: 'YYYY-MM-DD HH:MM' London time. destination: UK postcode, address or place name.
    arrive_by: 'HH:MM' on the landing day, or 'YYYY-MM-DD HH:MM'. passport: nationality (sets eGates/desks).
    border_queue_min: optional what-if that replaces the queue model, e.g. 45 for "what if the queue is 45 min".
    A UK postcode is the most reliable destination; for a place name, destination_matched says what TfL used.
    buffer_min reserves time before the deadline, including for latest_landing.
    Returns airside steps, options A/B/C (legs, fare, station to get off at, slack),
    line_notes and latest_landing (latest landing that still reaches arrive_by)."""
    ap = _airport(airport)
    term = _terminal(ap, terminal)
    land = _when(landing)
    goal = _when(arrive_by, land.date()) if arrive_by else None
    # HH:MM is explicitly same day. An already missed deadline must stay missed.
    if not destination.strip():
        raise ValueError("Destination is required")
    p = gp.plan(ap, term, land, destination, goal, passport or None, checked_bags, step_free,
                queue_min=border_queue_min, buffer_min=buffer_min)
    p.update(profile_dates=ac.profile_period(), buffer_min=buffer_min,
             passport_assumption=None if passport else "Staffed desk assumed")
    p["labels"] = {"live": "TfL journey planner", "model": "border queue model (OpenSky data)",
                   "estimate": "airside walking and bag times", "input": "from the traveller"}
    return _compact(p)


@server.tool()
@_clear_errors
def find_flights(origin: str, date: str, destination: str, arrive_by: str, passport: str = "",
                 checked_bags: bool = False, airport: str = "", step_free: bool = False,
                 late_margin_min: int = LATE_MARGIN_MIN, via: list[str] | None = None,
                 long_layover: bool = False, buffer_min: int = 15,
                 scheduled_legs: list[tt.Leg] | None = None,
                 depart_after_local: str = "") -> dict:
    """Search dated schedules for a London arrival date and destination deadline.
    Supply scheduled_legs from an airline or OTA.
    Each leg needs flight, origin and destination IATA codes, departure_local and arrival_local
    (YYYY-MM-DD HH:MM at each airport), source and London arrival terminal. Use via for hubs.
    Normal connections 35–250 min. Long 230–1450 min. Both endpoints inclusive.
    depart_after_local is an optional earliest scheduled takeoff at origin. Flight history
    can affect the delay scenario only after schedule pairing. Verify all connections."""
    if not origin.strip() or not destination.strip() or min(buffer_min, late_margin_min) < 0:
        raise ValueError("Supply origin, destination and nonnegative margins")
    if passport:
        ac.egate_check(passport)
    day = datetime.strptime(date, "%Y-%m-%d").date()
    goal = _when(arrive_by, day)
    legs = tt.schedules(scheduled_legs)
    hubs = via or []
    pairs = list(tt.pair(legs, origin, day, hubs, _airport(airport) if airport else "", long_layover))
    if depart_after_local:
        pairs = [(a,b,d) for a,b,d in pairs if (a or b).departure.astimezone(timezone.utc)
                 >= tt.local(depart_after_local,(a or b).origin).astimezone(timezone.utc)]
    meta = {"origin": origin, "via": hubs, "date": date, "arrive_by": arrive_by,
            "schedule_source": "request" if scheduled_legs is not None else "none",
            "connection_window_min": list(tt.window(long_layover)),
            "tolerance_min": tt.CONNECTION_TOLERANCE_MIN, "buffer_min": buffer_min,
            "late_margin_min": late_margin_min, "profile_dates": ac.profile_period(),
            "passport_assumption": None if passport else "Staffed desk assumed",
            "no_first_leg_data_for": [hub for hub in hubs if not any(
                tt.matches(l.origin, origin) and tt.matches(l.destination, hub) for l in legs)]}
    if not pairs:
        return dict(meta, flights=[], latest_that_works=None, truncated=False,
                    counts={"direct":0, "connections":0},
                    note="No matching dated schedules in these inputs. Obtain airline or OTA legs with dates and retry.")
    history = tt.load_delays()
    unique = sorted({last for _, last, _ in pairs}, key=lambda l:l.arrival.astimezone(timezone.utc))

    def evaluate(last):
        delay = tt.delay(last, history)
        allowance = max(late_margin_min, delay["delay_min"] or 0)
        land = (last.arrival.astimezone(timezone.utc) + timedelta(minutes=allowance)).astimezone(
            last.arrival.tzinfo).replace(tzinfo=None)
        row = {"flight":last.flight, "from":last.origin, "airport":last.destination,
               "terminal":last.terminal, "scheduled_departure":last.departure_local,
               "scheduled_landing":last.arrival_local, "source":last.source,
               "arrival_history":delay, "delay_allowance_min":allowance,
               "tested_landing":land.strftime("%H:%M"), "tested_date":land.date().isoformat(),
               "slack_min":None}
        if land >= goal:
            return dict(row, verdict="Landing too late")
        try:
            plan = gp.plan(last.destination, last.terminal, land, destination, goal, passport or None,
                           checked_bags, step_free, options=1, extras=False, buffer_min=buffer_min)
        except ac.QueueUnavailable as exc:
            return dict(row, verdict=str(exc), queue_status="unavailable")
        except tfl.TfLError:
            return dict(row, verdict="TfL unavailable")
        opt = (plan["options"] or [{}])[0]
        return dict(row, verdict=plan["verdict"], queue_status="uncalibrated",
                    border_queue_min=next((s["minutes"] for s in plan["airside"]
                                           if s["step"].startswith("Border queue")), None),
                    at_station=plan.get("ready_at_station"), door=opt.get("arrive"),
                    door_date=opt.get("arrive_date"), slack_min=opt.get("slack_min"),
                    destination_matched=plan.get("destination_matched"),
                    get_off_at=opt.get("get_off_at"),
                    route=" / ".join(l["line"] or l["mode"] for l in opt.get("legs",[]) if l["mode"]!="walking"))

    tested = unique[:MAX_FLIGHTS_TESTED]
    with ThreadPoolExecutor(max_workers=4) as pool:
        plans = dict(zip(tested, pool.map(evaluate, tested)))
    results = []
    for first, last, details in pairs:
        if last not in plans:
            continue
        row = dict(plans[last], type="direct", requires_connection_review=False)
        if first:
            delay = tt.delay(first, history)
            remaining = details["connection_min"] - (delay["delay_min"] or 0)
            row.update(type=f"connection via {last.origin}", requires_connection_review=True,
                       connection=dict(details, hub=last.origin, first_leg=first.flight,
                                       first_leg_from=first.origin, first_leg_source=first.source,
                                       first_leg_departure=first.departure_local,
                                       first_leg_lands_hub=first.arrival_local,
                                       london_flight_leaves_hub=last.departure_local,
                                       inbound_history=delay, tight=remaining < 45,
                                       projected_gap_min=remaining if delay["delay_min"] is not None else None))
        results.append(row)
    ok = [r for r in results if r["slack_min"] is not None and r["slack_min"] >= buffer_min
          and not r.get("connection",{}).get("tight")]
    return dict(meta, flights=results, truncated=len(tested)<len(unique),
                counts={"direct":sum(a is None for a,_,_ in pairs),
                        "connections":sum(a is not None for a,_,_ in pairs)},
                latest_that_works=max(ok,key=lambda r:(r["tested_date"],r["tested_landing"]),default=None),
                note="Timing shortlist only. Verify the ticket, minimum connection, transfers and entry rules. "
                     "Tight transfers remain visible but are excluded from latest_that_works. "
                     "Delay scenario uses the greater of late_margin_min and matched median lateness.")


class Schedule(BaseModel):
    """One through itinerary. Departure is local to the common origin, landing local to London."""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    flights: str = Field(min_length=1, max_length=120)
    airport: str
    terminal: str
    departure_local: str
    landing_london: str
    fare: float = Field(ge=0)
    hub: str | None = None
    hub_arrival_local: str | None = None
    hub_departure_local: str | None = None
    connection_min: int | None = Field(default=None, ge=0)
    minimum_connection_min: int | None = Field(default=None, ge=0)
    separate_tickets: bool = False


@server.tool()
@_clear_errors
def compare_itineraries(itineraries: list[Schedule], destination: str, arrive_by: str,
                        passport: str, checked_bags: bool, currency: str,
                        depart_after_local: str = "", buffer_min: int = 15,
                        late_margin_min: int = 15, step_free: bool = False, long_layover: bool = False) -> dict:
    """Rank supplied fares from ONE origin, all in one currency. Times are YYYY-MM-DD HH:MM.
    Use scheduled London landing, London deadline, and optional earliest local departure.
    Include total fare with bags. For connections supply hub IATA, scheduled hub_arrival_local and hub_departure_local.
    A duration alone requires review. Give the verified
    minimum for a connection or it will be flagged for review. Separate tickets require review.
    Check availability, transfers and travel documents independently."""
    if not 1 <= len(itineraries) <= MAX_FLIGHTS_TESTED or min(buffer_min, late_margin_min) < 0:
        raise ValueError("Provide 1–20 itineraries and nonnegative margins")
    if not destination.strip():
        raise ValueError("Destination is required")
    if not re.fullmatch("[A-Za-z]{3}", currency):
        raise ValueError("Supply one three-letter currency code")
    ac.egate_check(passport)
    goal = _when(arrive_by)
    earliest = _when(depart_after_local) if depart_after_local else None

    def evaluate(item):
        row = item.model_dump()
        ap = _airport(item.airport)
        terminal = _terminal(ap, item.terminal)
        dep = _when(item.departure_local)
        land = _when(item.landing_london) + timedelta(minutes=late_margin_min)
        row["tested_landing"] = land.isoformat(timespec="minutes")
        if earliest and dep < earliest:
            return dict(row, status="excluded", reason="Before earliest departure")
        if land >= goal:
            return dict(row, status="excluded", reason="Landing too late")
        gap, minimum = item.connection_min, item.minimum_connection_min
        times = (item.hub, item.hub_arrival_local, item.hub_departure_local)
        if any(times):
            if not all(times):
                return dict(row, status="review", reason="Incomplete scheduled hub times")
            hub = item.hub.upper()
            incoming = tt.local(item.hub_arrival_local, hub)
            outgoing = tt.local(item.hub_departure_local, hub)
            scheduled_gap = tt.minutes(incoming, outgoing)
            if gap is not None and scheduled_gap != gap:
                return dict(row, status="review", reason="Duration disagrees with schedule")
            if outgoing.astimezone(timezone.utc) >= tt.local(item.landing_london, ap).astimezone(timezone.utc):
                return dict(row, status="excluded", reason="Check the London arrival date")
            gap = scheduled_gap
            row.update(tt.connection(gap,long_layover))
            if not row["matches_window"]:
                return dict(row, status="excluded", reason="Outside scheduled search window")
        elif gap is not None:
            return dict(row, status="review", reason="Supply hub and both scheduled hub timestamps")
        elif long_layover:
            return dict(row, status="excluded", reason="No transfer")
        if minimum is not None and (gap is None or gap < minimum):
            return dict(row, status="excluded", reason="Missing or insufficient connection")
        try:
            plan = gp.plan(ap, terminal, land, destination, goal, passport, checked_bags,
                           step_free, options=1, extras=False, buffer_min=buffer_min)
        except (tfl.TfLError, ac.QueueUnavailable) as exc:
            return dict(row, status="unavailable", reason=str(exc) if isinstance(exc, ac.QueueUnavailable)
                        else "TfL unavailable")
        if not plan["options"]:
            return dict(row, status="unavailable", reason=plan["verdict"])
        best = plan["options"][0]
        row.update(route=best, airside=plan["airside"], destination_matched=plan["destination_matched"],
                   slack_min=best["slack_min"], alternative_places=plan["alternative_places"])
        if not best["meets_buffer"]:
            return dict(row, status="excluded", reason="Insufficient arrival margin")
        if item.separate_tickets or (gap is not None and (minimum is None or gap < 45)):
            return dict(row, status="review", reason="Verify connection or separate tickets")
        return dict(row, status="eligible")

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(evaluate, itineraries))
    priority = ["eligible", "review", "excluded", "unavailable"]
    results.sort(key=lambda r: (priority.index(r["status"]), r["fare"], r.get("slack_min", 0)))
    return {"currency": currency.upper(), "buffer_min": buffer_min, "late_margin_min": late_margin_min,
            "profile_dates": ac.profile_period(), "results": results,
            "recommended": results[0]["flights"] if results[0]["status"] == "eligible" else None,
            "note": "Supplied schedules and prices. Equal fares favour less waiting within the buffer. "
                    "Check disruptions with plan_trip and verify the ticket and travel documents."}


@server.tool()
@_clear_errors
def predict_pickup(airport: str, terminal: str, landing: str, passport: str,
                   checked_bags: bool, exit_walk_min: int | None = None,
                   border_queue_min: int | None = None) -> dict:
    """Estimate readiness at the arrivals meeting point, London YYYY-MM-DD HH:MM.
    Supply minutes for customs, exit and the walk to the agreed meeting point.
    Omit to get only the pre-exit estimate. Never dispatches a driver."""
    ap = _airport(airport)
    term = _terminal(ap, terminal)
    if exit_walk_min is not None and exit_walk_min < 0:
        raise ValueError("Exit time cannot be negative")
    ac.egate_check(passport)
    _, steps, _ = gp.airside(ap, term, _when(landing), passport, checked_bags, border_queue_min)
    station_walk = steps.pop()
    before_exit = _when(station_walk["date"] + " " + station_walk["time"])
    ready = None
    if exit_walk_min is not None:
        steps.append(dict(station_walk, step="Customs and walk to pickup", minutes=exit_walk_min, source="input"))
        ready = (before_exit + timedelta(minutes=exit_walk_min)).isoformat(timespec="minutes")
    return {"airport": ap, "terminal": term, "pre_exit_london": before_exit.isoformat(timespec="minutes"),
            "pickup_london": ready, "steps": steps, "profile_dates": ac.profile_period(),
            "note": "Estimate only. Confirm with passenger." if ready else "Supply exit_walk_min for pickup time."}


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
        transport_security=TransportSecuritySettings(allowed_hosts=_hosts(), allowed_origins=["https://claude.ai", "https://chatgpt.com"]))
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
