"""Triplanner's stateless, read-only Streamable HTTP MCP server."""
import functools
import hashlib
import hmac
import inspect
import json
import logging
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from pydantic import BaseModel, Field, ConfigDict
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent, ToolAnnotations

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
sys.path[:0] = [str(ROOT / "air"), str(ROOT / "ground")]

import usage
import refresh
from air import history, live, registry, timetable as tt
from air.search import FlightSearch, HotelSearch, Party, Provider, TRIP, search_coverage, task_key
import arrival_check as ac
import ground_plan as gp
import services
import tfl_api as tfl

LATE_MARGIN_MIN = 15
MAX_FLIGHTS_TESTED = 20
MAX_SHOPPING_OFFERS = 42  # Two airports x (general, direct, five hubs) x three offers.
LABELS = {"live": "TfL journey and status, FR24 confirmed status or dated flight connector",
          "model": "border queue, scenario slack and pickup range", "estimate": "airport movement and bags",
          "historic": "observed flights only", "input": "traveller or ticket"}
INSTRUCTIONS = """Plan trips and pickups only. Never book or calculate times yourself. Never infer nationality.
Ask travellers for passport country or eGate use, purpose, address, deadline or hotel, departure city and date,
party size and bags. If country and eGate use are withheld, leave both unset and state standard staffed queue.
Recap and wait for confirmation before searching. Ask how to rank. For flight shopping call find_flights with
origin, departure date, passengers, checked_bags and selected providers. History is unverified.
After ANY flight or requested hotel search (Booking.com, Expedia, Trip.com or another plugin), call
check_search_coverage with all active logs. Record provider, id and outcome in the correct attempts list.
Run each pending_searches item via its provider's native search tool and recheck until none remain.
Use only selected providers. Report unavailable plugins and unsupported filters. Never invent a call.
Pass the same flight search and dated offers with provider labels to compare_itineraries. Only direct or
one-transfer trips are supported. Disclose gaps. Show the best five when available and total unique offers.
Never send passport data to travel plugins, invent data or substitute web results.
For drivers ask for flight, arrival date, terminal, bags, assistance and meeting-point walk. Use flight_info only for
confirmed flights. Planning is public. Only fresh paid lookups require authorisation. Never request credentials in chat.
If live status is unavailable, say so. Ask for a ticket time or passenger update to plan a clearly labelled scenario
with plan_trip or predict_pickup. Never claim a schedule is a live observation."""


class TriplannerServer(MCPServer):
    async def call_tool(self, name, arguments, context=None):
        try:
            response = await super().call_tool(name, arguments, context)
        except ToolError:
            usage.record("input", errors=1)
            error = {"source": "input", "reason": "Missing or invalid arguments. Check required fields."}
            return CallToolResult(content=[TextContent(type="text", text=json.dumps(error))],
                                  structured_content=error, is_error=True)
        if isinstance(response, CallToolResult) and (response.structured_content or {}).get("reason"):
            response.is_error = True
        return response


server = TriplannerServer(name="triplanner", title="Triplanner", instructions=INSTRUCTIONS)
logger = logging.getLogger("triplanner")


def _hosts():
    hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
    for name in ("CONNECTOR_PUBLIC_HOST", "RENDER_EXTERNAL_HOSTNAME"):
        if public := os.getenv(name):
            hosts += [public, f"{public}:*"]
    return hosts


def _tool(fn):
    """Keep direct Python compatibility. Convert all MCP failures to safe data."""
    signature = inspect.signature(fn)

    @functools.wraps(fn)
    def checked(*args, **kwargs):
        values = signature.bind(*args, **kwargs)
        values.apply_defaults()
        args_by_name = values.arguments
        code = args_by_name.get("airport", "")
        try:
            if code or (code == "" and "airport" in args_by_name and fn.__name__ != "find_flights"):
                args_by_name["airport"] = registry.resolve(code)
            elif not registry.ENABLED:
                raise registry.Uncovered()
            for item in args_by_name.get("itineraries", []):
                registry.resolve(item.airport)
            supplied = args_by_name.get("scheduled_legs") or []
            origins = {leg.origin for leg in supplied}
            for leg in supplied:
                if fn.__name__ == "flight_info" or (not code and leg.destination not in origins):
                    registry.resolve(leg.destination)
            return fn(**args_by_name)
        except registry.Uncovered:
            return {"source": "registry", "reason": "not covered yet",
                    "covered_airports": {a: c["name"] for a, c in registry.ENABLED.items()}}
        except usage.SourceError as exc:
            return {"source": exc.source, "reason": exc.reason}
        except tfl.TfLError as exc:
            return {"source": "TfL", "reason": f"request failed ({exc.status})"}
        except ac.QueueUnavailable:
            return {"source": "border model", "reason": "queue unavailable"}
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    @functools.wraps(fn)
    def invoke(*args, **kwargs):
        usage.cost.set(0)
        values = signature.bind(*args, **kwargs)
        values.apply_defaults()
        airport = values.arguments.get("airport")
        try:
            result = checked(*args, **kwargs)
        except ToolError as exc:
            result = {"source": "input", "reason": str(exc)}
        except Exception:
            result = {"source": "Triplanner", "reason": "tool unavailable"}
        failed = "reason" in result or bool(result.get("errors"))
        logger.info(json.dumps(dict(tool=fn.__name__, airport=airport if airport in registry.ENABLED else None,
                                    outcome="error" if failed else "ok", credits=usage.cost.get())))
        usage.record("tool." + fn.__name__, errors=failed)
        if fn.__name__ == "find_flights" and values.arguments.get("scheduled_legs") is None:
            usage.record("historic", errors=failed)
        if fn.__name__ in ("plan_trip", "predict_pickup", "compare_itineraries"):
            usage.record("border model", errors=result.get("source") == "border model")
        return result

    local = fn.__name__ in ("check_passport", "check_search_coverage")
    server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=not local))(invoke)
    return checked


_airport = registry.resolve
_terminal = registry.terminal


def _when(text, base_date=None, airport=None):
    if base_date and re.fullmatch(r"\d\d:\d\d", text):
        text = f"{base_date} {text}"
    return tt.local(text, airport or next(iter(registry.ENABLED))).replace(tzinfo=None)


def _queue(passport, egate):
    if egate is not None:
        return egate
    if passport.strip():
        return bool(ac.egate_check(passport)["egate_eligible"])
    return False


def _assumption(passport, egate):
    if not passport.strip() and egate is None:
        return "Standard staffed queue assumed"
    return "eGates" if _queue(passport, egate) else "Staffed desks"


def _provider(airport, field):
    name = registry.ENABLED[airport][field]
    if name != "TfL":
        raise usage.SourceError(name, "source unavailable")


@_tool
def check_passport(nationality: str = "", airport: str = "LHR", egate: bool | None = None) -> dict[str, object]:
    """Indicative UK queue. Prefer declared eGate use. Omit both to use standard desks."""
    if nationality and egate is None:
        return ac.egate_check(nationality, entering=registry.ENABLED[airport]["country"])
    return {"queue": _assumption(nationality, egate), "egate_eligible": bool(egate),
            "note": "Indicative only. Check age and travel document rules."}


@_tool
def flight_info(flight_number: str, date: str, scheduled_legs: list[tt.Leg] | None = None,
                airport: str = "LHR", confirmed: bool = False, baseline_landing: str = "",
                departure_local: str = "", origin: str = "") -> dict[str, object]:
    """Confirmed flight only. Ticket lookup and cached status are public. Fresh FR24 calls need authorisation.
    Date is scheduled local arrival YYYY-MM-DD. Never ask for a token in chat.
    Supply baseline_landing from ticket for movement checks, and departure_local + origin IATA
    for the hourly recheck start. Supplied scheduled_legs only look up tickets offline."""
    day = datetime.strptime(date, "%Y-%m-%d").date()
    if scheduled_legs is not None:
        rows = [leg.model_dump() for leg in tt.schedules(scheduled_legs)
                if tt.key(leg.flight) == tt.key(flight_number) and leg.arrival.date() == day
                and leg.destination == airport]
        return {"matches": rows, "source": "supplied schedule"}
    if not confirmed:
        raise ValueError("Confirm the flight before requesting FR24")
    window = {}
    if departure_local:
        depart = tt.local(departure_local, origin.upper())
        start = (depart.astimezone(timezone.utc) - timedelta(hours=6)).astimezone(depart.tzinfo)
        window = dict(recheck_start=start.isoformat(timespec="minutes"), departure_timezone=str(depart.tzinfo),
                      frequency="hourly until landing")
    try:
        return dict(live.lookup(flight_number, day, airport, baseline_landing), **window)
    except usage.SourceError as exc:
        result = dict(source=exc.source, reason=exc.reason, **window)
        if exc.reason == usage.LIMIT:
            match = next((r for r in history.database() if r["flight"] == tt.key(flight_number)
                          and r["destination"] == airport), None)
            result["fallback"] = (dict(match, source="historic", status=history.LABEL) if match else
                                  dict(source="model", note="Use a supplied ticket landing for model timing only"))
        return result


@_tool
def plan_trip(airport: str, terminal: str, landing: str, destination: str, arrive_by: str = "",
              passport: str = "", checked_bags: bool = False, step_free: bool = False,
              border_queue_min: int | None = None, buffer_min: int = 15, egate: bool | None = None,
              landing_delay_min: int = 0, avoid_lines: list[str] | None = None) -> dict[str, object]:
    """Landing to door via TfL. Supply dated local landing and deadline (HH:MM means same day).
    Use landing_delay_min or border_queue_min for scenarios. Supply disrupted line IDs in avoid_lines."""
    _provider(airport, "ground")
    term = _terminal(airport, terminal)
    initial = tt.local(landing, airport)
    goal = _when(arrive_by, initial.date(), airport) if arrive_by else None
    land = (initial.astimezone(timezone.utc) + timedelta(minutes=landing_delay_min)).astimezone(initial.tzinfo)
    if not destination.strip():
        raise ValueError("Destination is required")
    p = gp.plan(airport, term, land.replace(tzinfo=None), destination, goal, _queue(passport, egate),
                checked_bags, step_free, queue_min=border_queue_min, buffer_min=buffer_min, avoid_lines=avoid_lines)
    p.update(profile_dates=ac.profile_period(), buffer_min=buffer_min, timezone=str(initial.tzinfo),
             passport_assumption=_assumption(passport, egate), labels=LABELS)
    return p


@_tool
def find_flights(origin: str, date: str, destination: str = "", arrive_by: str = "", passport: str = "",
                 checked_bags: bool = False, airport: str = "", step_free: bool = False,
                 late_margin_min: int = LATE_MARGIN_MIN, via: list[str] | None = None,
                 long_layover: bool = False, buffer_min: int = 15,
                 scheduled_legs: list[tt.Leg] | None = None, depart_after_local: str = "",
                 egate: bool | None = None, passengers: Party | None = None,
                 providers: list[Provider] | None = None) -> dict[str, object]:
    """Start shopping with the origin city or IATA, local departure date YYYY-MM-DD, passengers
    (default one adult) and checked_bags. Omit airport for all covered arrivals. No live calls.
    Name the selected flight providers (default Trip.com). Use check_search_coverage for any provider.
    Legacy scheduled_legs mode instead tests supplied legs by arrival date and requires a deadline."""
    if not origin.strip():
        raise ValueError("Supply departure city or airport")
    day = datetime.strptime(date, "%Y-%m-%d").date()
    if scheduled_legs is None:
        search = FlightSearch(origin=origin, departure_date=day, passengers=passengers or Party(),
                              checked_bags=checked_bags, airport=airport, via=via, long_layover=long_layover,
                              providers=providers or [TRIP])
        historic = search.shortlist()
        tasks = search.tasks(search.providers, historic["hubs"])
        plan = {task_key(t["provider"], t["id"]): t.get("arguments", t) for t in tasks if "unsupported" not in t}
        return dict(search=search.model_dump(mode="json"), search_plan=plan,
                    instructions="Run general queries with each selected provider. Plain arguments are for Trip.com "
                    "search_flights. Map other providers' criteria to their native tools. Append provider, id, "
                    "status and any error detail to search.attempts after each query. Call check_search_coverage "
                    "after any flight or hotel plugin, run pending_searches and recheck before comparing. "
                    "Disclose and omit offers with multiple transfers or unsupported airports. Never infer an empty "
                    "search from a failure or an omitted route. If no connector, show unpriced history only.",
                    passport_assumption=_assumption(passport, egate), **historic)
    passport = _queue(passport, egate)
    if not origin.strip() or not destination.strip() or min(buffer_min, late_margin_min) < 0:
        raise ValueError("Supply origin, destination and nonnegative margins")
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
    delays = tt.load_delays()
    unique = sorted({last for _, last, _ in pairs}, key=lambda l:l.arrival.astimezone(timezone.utc))

    def evaluate(last):
        delay = tt.delay(last, delays)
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
            plan = gp.plan(last.destination, last.terminal, land, destination, goal, passport,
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
            delay = tt.delay(first, delays)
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


@_tool
def check_search_coverage(search: FlightSearch | None = None, hotel: HotelSearch | None = None) -> dict[str, object]:
    """Check after any Trip.com, Booking.com, Expedia or other connected travel search. Supply the
    flight search from find_flights and/or a requested hotel stay with providers and dates.
    Append provider, id (general-LHR, DXB-LGW or hotel), status and issue detail in each log.
    Use results or empty for success, partial for incomplete results, failed for errors,
    unsupported for missing filters or id '*' with unavailable for an inaccessible provider.
    Execute pending_searches via their native plugins, then recheck. No network calls or stored sessions."""
    if not search and not hotel:
        raise ValueError("Supply a flight search, a hotel stay or both")
    return search_coverage(*(log for log in (search, hotel) if log is not None))


class Schedule(BaseModel):
    """One through itinerary. Departure is local to the common origin, landing local to London."""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    flights: str = Field(min_length=1, max_length=120)
    airport: str
    terminal: str
    departure_local: str
    landing_london: str
    origin: str = ""
    fare: float = Field(ge=0)
    provider: Provider | None = None
    hub: str | None = None
    hub_arrival_local: str | None = None
    hub_departure_local: str | None = None
    connection_min: int | None = Field(default=None, ge=0)
    minimum_connection_min: int | None = Field(default=None, ge=0)
    separate_tickets: bool = False


def _numbers(value):
    return tuple(tt.key(s) for s in re.split(r"[ ,/+]+", value.strip()))


def _unique_offers(offers):
    """Keep the cheapest like-for-like fare. Distinct transfers and ticket terms matter."""
    unique = {}
    for item in offers:
        times = tuple((t or "").replace("T", " ") for t in (
            item.departure_local, item.hub_arrival_local, item.hub_departure_local, item.landing_london))
        key = (_numbers(item.flights), item.origin.upper(), (item.hub or "").upper(),
               _airport(item.airport), times, item.separate_tickets, item.minimum_connection_min,
               item.connection_min)
        if key not in unique or item.fare < unique[key].fare:
            unique[key] = item
    return list(unique.values())


@_tool
def compare_itineraries(itineraries: list[Schedule], destination: str, arrive_by: str = "",
                        passport: str = "", checked_bags: bool = False, currency: str = "GBP",
                        depart_after_local: str = "", buffer_min: int = 15,
                        late_margin_min: int = 15, step_free: bool = False, long_layover: bool = False,
                        rank_by: Literal["cost", "duration", "connections", "deadline"] = "cost",
                        egate: bool | None = None, departure_date: str = "", shortlist: list[str] | None = None,
                        party_size: int = 1, avoid_lines: list[str] | None = None,
                        search: FlightSearch | None = None) -> dict[str, object]:
    """For shopping, pass search with all attempts from check_search_coverage. Compare up to 42 unique
    offers together. Name each offer's provider when combining plugins. Omit search only for a standalone
    comparison. Supply origin IATA, the requested local
    departure_date and shortlist flight strings ('AA1 BA2' for a connection). Use total party fares
    including bags, one currency. Provide dated airport-local times. Deadline is optional for holidays.
    Use an empty list only after a successful connector search with no matches."""
    coverage = None
    if search:
        coverage = search.coverage()
        if not coverage["ready_to_compare"]:
            return dict(coverage=coverage, results=[], missing=[], recommended=None, note=coverage["action"])
        if not departure_date:
            departure_date = search.departure_date.isoformat()
        if (departure_date != search.departure_date.isoformat() or checked_bags != search.checked_bags
                or long_layover != search.long_layover or party_size != sum(search.passengers.model_dump().values())):
            raise ValueError("Match the date, party size, bags and layover mode of the original search")
        if any(i.origin.upper() not in tt.airports() or not tt.matches(i.origin.upper(), search.origin)
               or (search.airport and _airport(i.airport) != _airport(search.airport)) for i in itineraries):
            raise ValueError("Use only offers matching the origin and arrival airport of this search")
    if min(buffer_min, late_margin_min) < 0 or party_size < 1:
        raise ValueError("Provide a party size and nonnegative margins")
    if rank_by == "deadline" and not arrive_by:
        raise ValueError("A deadline is required for deadline ranking")
    if departure_date:
        datetime.strptime(departure_date, "%Y-%m-%d")
        if any(not i.origin for i in itineraries):
            raise ValueError("Supply the origin IATA for every dated offer")
    if rank_by == "duration" and any(not i.origin for i in itineraries):
        raise ValueError("Duration requires origin IATA")
    if not departure_date and shortlist:
        raise ValueError("Supply the requested departure_date for verification")
    if not destination.strip():
        raise ValueError("Destination is required")
    if not re.fullmatch("[A-Za-z]{3}", currency):
        raise ValueError("Supply one three-letter currency code")
    queue = _queue(passport, egate)
    goal = _when(arrive_by) if arrive_by else None
    dated = [i for i in itineraries if not departure_date or i.departure_local[:10] == departure_date]
    if search:
        # A reported hit must contribute a dated candidate for that airport
        # and category. One offer can legitimately occur in several searches.
        supplied = set()
        providers, _ = search.reports()
        hits = set(coverage["completed"]) - set(coverage["empty"])
        usable = hits | {task_key(g["provider"], g["id"]) for g in coverage["gaps"] if g["status"] == "partial"}
        for item in dated:
            if not item.provider and len(providers) > 1:
                raise ValueError("Specify the provider of each offer for a multi-provider search")
            provider = item.provider or providers[0]
            if provider not in providers:
                raise ValueError("Report the provider's searches before including its offers")
            airport = _airport(item.airport)
            category = item.hub.upper() if item.hub else "direct"
            matches = {task_key(provider, f"general-{airport}"), task_key(provider, f"{category}-{airport}")}
            if not matches & usable:
                raise ValueError(f"No matching reported offer from {provider} for {airport}")
            supplied.update(matches)
        if hits - supplied:
            raise ValueError("Include matching dated offers or correct the reported outcomes for "
                             + ", ".join(sorted(hits - supplied)))
    candidates = _unique_offers(dated)
    limit = MAX_SHOPPING_OFFERS if search else MAX_FLIGHTS_TESTED
    if len(candidates) > limit:
        raise ValueError(f"Compare at most {limit} unique offers per call. Split into batches.")

    def evaluate(item):
        row = item.model_dump()
        ap = _airport(item.airport)
        terminal = _terminal(ap, item.terminal)
        _provider(ap, "ground")
        origin = item.origin.upper()
        dep = tt.local(item.departure_local, origin) if origin else _when(item.departure_local)
        landing = tt.local(item.landing_london, ap)
        land = (landing.astimezone(timezone.utc) + timedelta(minutes=late_margin_min)).astimezone(
            landing.tzinfo).replace(tzinfo=None)
        row.update(tested_landing=land.isoformat(timespec="minutes"), verified=bool(departure_date),
                   duration_min=tt.minutes(dep, landing) if origin else None, connections=int(bool(item.hub)),
                   departure_timezone=str(dep.tzinfo) if origin else None, arrival_timezone=str(landing.tzinfo))
        if origin and row["duration_min"] <= 0:
            return dict(row, status="excluded", reason="Invalid departure or arrival date")
        if depart_after_local:
            early = tt.local(depart_after_local, origin) if origin else _when(depart_after_local)
            if dep < early:
                return dict(row, status="excluded", reason="Before earliest departure")
        gap, minimum = item.connection_min, item.minimum_connection_min
        times = (item.hub, item.hub_arrival_local, item.hub_departure_local)
        if any(times):
            if not all(times):
                return dict(row, status="review", reason="Incomplete scheduled hub times")
            hub = item.hub.upper()
            incoming = tt.local(item.hub_arrival_local, hub)
            outgoing = tt.local(item.hub_departure_local, hub)
            if origin and tt.minutes(dep, incoming) <= 0:
                return dict(row, status="excluded", reason="Invalid first leg dates")
            row["hub_timezone"] = str(incoming.tzinfo)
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
            plan = gp.plan(ap, terminal, land, destination, goal, queue, checked_bags,
                           step_free, options=2, extras=False, buffer_min=buffer_min, avoid_lines=avoid_lines)
        except (tfl.TfLError, ac.QueueUnavailable) as exc:
            if isinstance(exc, ac.QueueUnavailable):
                return dict(row, status="unavailable", source="border model", reason="queue unavailable")
            return dict(row, status="unavailable", source="TfL", reason=f"request failed ({exc.status})")
        if not plan["options"]:
            return dict(row, status="unavailable", source="TfL", reason=plan["verdict"])
        best = plan["options"][0]
        row.update(route=best, airside=plan["airside"], destination_matched=plan["destination_matched"],
                   slack_min=best["slack_min"], alternative_places=plan["alternative_places"])
        row.update(border_queue_min=next((s["minutes"] for s in plan["airside"]
                                          if s["step"].startswith("Border queue")), None),
                   backup=plan["options"][1:2], verdict=plan["verdict"])
        if goal and not best["meets_buffer"]:
            return dict(row, status="excluded", reason="Insufficient arrival margin")
        if item.separate_tickets or (gap is not None and (minimum is None or gap < 45)):
            return dict(row, status="review", reason="Verify connection or separate tickets")
        return dict(row, status="eligible")

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(evaluate, candidates))
    priority = ["eligible", "review", "excluded", "unavailable"]

    def ranking(row):
        scores = {"cost": row["fare"], "duration": row["duration_min"],
                  "connections": row["connections"], "deadline": -(row.get("slack_min") or 0)}
        return priority.index(row["status"]), scores[rank_by], row["fare"], row["duration_min"] or 0

    results.sort(key=ranking)
    eligible = [r for r in results if r["status"] == "eligible"]
    cheapest = min(eligible, key=lambda r: r["fare"], default=None)
    shortest = min((r for r in eligible if r["duration_min"]), key=lambda r: r["duration_min"], default=None)
    for row in results:
        row["cheapest"] = bool(cheapest and row in eligible and row["fare"] == cheapest["fare"])
        row["shortest"] = bool(shortest and row in eligible and row["duration_min"] == shortest["duration_min"])
        row["hint"] = row.get("reason") or ("Cheapest and shortest" if row["cheapest"] and row["shortest"]
                       else "Lowest fare" if row["cheapest"] else "Shortest" if row["shortest"]
                       else "Direct" if not row["connections"] else "Allow for the transfer")

    found = {_numbers(row["flights"]) for row in results}
    missing = [dict(flights=f, status="not in supplied offers") for f in (shortlist or [])
               if _numbers(f) not in found]
    summary = {status: sum(row["status"] == status for row in results) for status in priority}
    summary.update(unique_offers=len(results), duplicates_removed=len(dated) - len(results),
                   different_date=len(itineraries) - len(dated))
    if goal:
        summary["meets_buffer"] = sum(bool(row.get("route", {}).get("meets_buffer")) for row in results)
    return dict(currency=currency.upper(), party_size=party_size, rank_by=rank_by,
                coverage=coverage, summary=summary,
                buffer_min=buffer_min, late_margin_min=late_margin_min, labels=LABELS,
                passport_assumption=_assumption(passport, egate), results=results, missing=missing,
                recommended=eligible[0]["flights"] if eligible else None, attribution=services.ATTRIBUTION,
                errors=[{"source": r["source"], "reason": r["reason"]}
                        for r in results if r["status"] == "unavailable"],
                note=(coverage["action"] if coverage else "Standalone comparison. Search coverage unreported.")
                + " Duration is departure to landing. Route and spare minutes include the delay scenario.")


@_tool
def predict_pickup(airport: str, terminal: str, landing: str, passport: str = "",
                   checked_bags: bool = False, exit_walk_min: int | None = None,
                   border_queue_min: int | None = None, egate: bool | None = None,
                   assistance: bool = False, assistance_min: int | None = None,
                   taxi_min: int | None = None) -> dict[str, object]:
    """Touchdown to meeting point. Supply walk minutes including customs, and any agreed
    assistance allowance. Range is a planning margin, not a statistical confidence interval."""
    term = _terminal(airport, terminal)
    initial = tt.local(landing, airport)
    config = registry.ENABLED[airport]
    if assistance and assistance_min is None:
        raise ValueError("Supply the passenger's assistance allowance in minutes")
    if any(v is not None and not 0 <= v <= 1440 for v in (exit_walk_min, taxi_min, assistance_min)):
        raise ValueError("Check walk, taxi and assistance minutes")
    taxi = config["taxi_min"] if taxi_min is None else taxi_min

    def at(minutes):
        return (initial.astimezone(timezone.utc) + timedelta(minutes=minutes)).astimezone(initial.tzinfo)

    def stamp(minutes):
        return at(minutes).isoformat(timespec="minutes")

    def step(label, minute, duration, source):
        return dict(date=at(minute).date().isoformat(), time=at(minute).strftime("%H:%M"),
                    step=label, minutes=duration, source=source)

    steps = [step(f"Land at {airport} {term}", 0, 0, "input"),
             step("Taxi to stand", 0, taxi, "input" if taxi_min is not None else "estimate")]
    if assistance_min:
        steps.append(step("Assistance", taxi, assistance_min, "input"))
    elapsed = taxi + (assistance_min or 0)
    _, airside, _ = gp.airside(airport, term, at(elapsed).replace(tzinfo=None),
                               _queue(passport, egate), checked_bags, border_queue_min)
    for s in airside[1:-1]:
        steps.append(step(s["step"], elapsed, s["minutes"], s["source"]))
        elapsed += s["minutes"]
    before_exit = stamp(elapsed)
    pickup = interval = None
    margin = config["pickup_margin_min"]
    if exit_walk_min is not None:
        steps.append(step("Customs and walk to pickup", elapsed, exit_walk_min, "input"))
        elapsed += exit_walk_min
        pickup = stamp(elapsed)
        interval = [stamp(max(0, elapsed - margin)), stamp(elapsed + margin)]
    return dict(airport=airport, terminal=term, pre_exit_london=before_exit, pickup_london=pickup,
                range_local=interval, be_there=interval[0] if interval else None, steps=steps,
                timezone=str(initial.tzinfo), labels=LABELS, range_margin_min=margin,
                passport_assumption=_assumption(passport, egate),
                note="Model range. Confirm with passenger." if pickup else "Supply exit_walk_min for pickup time.")


@_tool
def line_status(lines: list[str] | None = None, date: str = "", airport: str = "LHR",
                modes: list[str] | None = None) -> dict[str, object]:
    """Live or dated TfL reports. Pass any TfL lines or modes such as national-rail, bus, tube,
    river-bus or tram. With neither, checks the airport's main lines. Pass avoid_lines to plan_trip."""
    _provider(airport, "status")
    names = lines or ([] if modes else registry.ENABLED[airport]["lines"])
    result = services.reports(names, date, modes)
    if result["errors"] and all("disrupted" not in r for r in result["lines"]):
        result["reason"] = result["errors"][0]["reason"]
    return result


def http_app():
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.responses import PlainTextResponse

    app = server.streamable_http_app(
        json_response=True, stateless_http=True,
        transport_security=TransportSecuritySettings(allowed_hosts=_hosts(), allowed_origins=["https://chatgpt.com"]))
    app.add_route("/health", lambda request: PlainTextResponse("ok"), methods=["GET", "HEAD"])
    tokens = {hashlib.sha256(v.strip().encode()).hexdigest()
              for v in os.getenv("TESTER_TOKENS", "").split(",") if v.strip()}

    async def check(request, call_next):
        if request.url.path == "/health" and request.method in ("GET", "HEAD"):
            return await call_next(request)
        if request.url.path == "/internal/refresh" and request.method == "POST":
            return await refresh.handle(request)
        # Discovery and free tools stay available even when credentials are absent
        # or stale. Only a verified identity can reserve provider credits.
        identity = ""
        headers = request.headers.getlist("authorization")
        if len(headers) == 1:
            scheme, _, value = headers[0].partition(" ")
            if scheme.lower() == "bearer" and value:
                digest = hashlib.sha256(value.encode()).hexdigest()
                if any(hmac.compare_digest(digest, t) for t in tokens):
                    identity = digest
        reset = usage.tester.set(identity)
        try:
            return await call_next(request)
        finally:
            usage.tester.reset(reset)

    app.add_middleware(BaseHTTPMiddleware, dispatch=check)
    return app


if __name__ == "__main__":
    import uvicorn
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    for name in ("mcp", "httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    uvicorn.run(http_app(), host="0.0.0.0" if os.getenv("PORT") else "127.0.0.1",
                port=int(os.getenv("PORT", "8000")), access_log=False)
