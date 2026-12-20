"""
Ground plan: from landing to the door, with a verdict against the goal time.

  landing → off the plane → walk to border → queue (arrival_check) → bags
          → walk to the airport station → TfL journey (live) → get off at the last station → door

Each step carries a source label so the answer can say how sure it is:
  live       TfL journey planner / line status
  model      border queue from arrival_check (OpenSky profile)
  estimate   airside walking and bag times from data/airport_walk_times.csv

Usage:
  python ground_plan.py --airport LHR --terminal T3 --land "2026-12-10 07:05" \
      --to "SE1 9RA" --by 10:00 --passport China --bags
"""
import argparse
from math import floor
from zoneinfo import ZoneInfo
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parent / "air"))   # arrival_check.py lives in ../air

import services
import tfl_api as tfl                           # noqa: E402

COMFORT_MIN = 15          # slack at or above this: "comfortable"; 0 to 15: "tight"
BAG_AFTER_BORDER_MIN = 5  # walk from border to belt, if bags are already out
WALK_LEG_IGNORE_MIN = 10  # TfL's first walk from the station point is already in our airside times

_csv = HERE / "data" / "airport_walk_times.csv"
AIRSIDE = pd.read_csv(_csv if _csv.exists() else HERE / "airport_walk_times.csv").set_index(["airport", "terminal"])


# ---------------------------------------------------------------- airside
def border_queue(airport, terminal, at, passport, own_queue_pax=0):
    """Minutes in the border queue if you reach it at datetime `at`. Uses arrival_check."""
    import arrival_check as ac
    eligible = passport if isinstance(passport, bool) else (ac.egate_check(passport)["egate_eligible"] if passport else False)
    q = ac.queue_at(airport, terminal, ac.DAYS[at.weekday()], at.hour * 60 + at.minute,
                    bool(eligible), own_queue_pax)
    return round(q["wait_min"]), ("eGates" if eligible else "staffed desks"), "model (uncalibrated)"


LONDON = ZoneInfo("Europe/London")


def _utc(local):
    # Internal local datetimes retain fold, including repeated autumn hours.
    return local.replace(tzinfo=LONDON).astimezone(timezone.utc)


def shift(local, minutes):
    return (_utc(local) + timedelta(minutes=float(minutes))).astimezone(LONDON).replace(tzinfo=None)


def airside(airport, terminal, landing, passport=None, bags=False, queue_min=None, own_queue_pax=0):
    """Timeline from landing to standing at the airport station."""
    if queue_min is not None and queue_min < 0:
        raise ValueError("Queue minutes cannot be negative")
    a = AIRSIDE.loc[(airport, terminal)]
    steps, t = [], landing

    def add(label, minutes, source):
        nonlocal t
        start = t
        t = shift(t, minutes)
        steps.append({"date": start.date().isoformat(), "time": start.strftime("%H:%M"), "step": label, "minutes": round(float(minutes)),
                      "source": source})

    steps.append({"date": landing.date().isoformat(), "time": landing.strftime("%H:%M"), "step": f"Land at {airport} {terminal}",
                  "minutes": 0, "source": "input"})
    add("Off the plane", a.deplane_min, "estimate")
    add("Walk to the border", a.walk_to_border_min, "estimate")
    if queue_min is None:
        queue_min, queue_type, src = border_queue(airport, terminal, t, passport, own_queue_pax)
    else:
        queue_type, src = "what-if", "input"
    add(f"Border queue ({queue_type})", queue_min, src)
    if bags:
        ready = shift(landing, a.bags_ready_after_landing_min)
        wait = max(BAG_AFTER_BORDER_MIN, (_utc(ready) - _utc(t)).total_seconds() / 60)
        add("Collect bags", wait, "estimate")
    add("Walk to the airport station", a.to_station_min, "estimate")
    return t, steps, (float(a.station_lat), float(a.station_lon))


# ---------------------------------------------------------------- TfL journey
def station_origin(airport, terminal):
    """ICS code of the airport station, so TfL adds no walk from a map point.
    Found once with StopPoint search (cached 7 days); falls back to lat,lon."""
    row = AIRSIDE.loc[(airport, terminal)]
    try:
        res = tfl.stop_search(row.station_name)
        for m in res.get("matches", []):
            if m.get("icsId") and row.station_name.lower() in m.get("name", "").lower():
                return m["icsId"]
    except Exception:
        pass
    return f"{row.station_lat},{row.station_lon}"


def _dt(s):
    dt = datetime.fromisoformat(s)
    if dt.tzinfo:
        return dt.astimezone(LONDON).replace(tzinfo=None)
    if dt.replace(tzinfo=LONDON).utcoffset() != dt.replace(tzinfo=LONDON, fold=1).utcoffset():
        raise tfl.TfLError(502, "Ambiguous or nonexistent local time", "TfL")
    return dt


def transit_legs(journey):
    """Legs that are not walks, plus the final walk (kept: it reaches the door)."""
    legs = journey["legs"]
    if len(legs) > 1 and legs[0]["mode"]["id"] == "walking" and legs[0]["duration"] <= WALK_LEG_IGNORE_MIN:
        legs = legs[1:]
    return legs


def journey_resolved(origin, destination, **kw):
    """tfl.journey, but when TfL cannot match a place name it returns candidate places
    instead of journeys; take the best match and ask again.
    Returns (response, destination used, readable name of what was matched or None)."""
    res = tfl.journey(origin, destination, **kw)
    if res.get("journeys"):
        return res, destination, None
    dis = res.get("toLocationDisambiguation") or {}
    opts = dis.get("disambiguationOptions") or []
    if dis.get("matchStatus") != "list" or not opts:
        return res, destination, None
    # TfL searches all of Britain, so "King's Cross" can match a bus stop in Buckinghamshire:
    # prefer places inside Greater London, then the best match.
    def in_london(o):
        p = o.get("place") or {}
        return 51.28 <= (p.get("lat") or 0) <= 51.70 and -0.52 <= (p.get("lon") or 0) <= 0.34
    # A road and a station can have the same name. Preserve the alternatives.
    best = max(opts, key=lambda o: (in_london(o), o.get("matchQuality", 0) or 0))
    place = best.get("place") or {}
    new = best.get("parameterValue") or (f"{place['lat']},{place['lon']}" if place.get("lat") else None)
    if not new:
        return res, destination, None
    chosen = tfl.journey(origin, new, **kw)
    chosen = dict(chosen, alternative_places=[
        (opt.get("place") or {}).get("commonName") for opt in opts
        if opt is not best and (opt.get("place") or {}).get("commonName")][:4])
    return chosen, new, place.get("commonName") or new


def describe_journey(j):
    legs = transit_legs(j)
    out = []
    for leg in legs:
        out.append({
            "date": _dt(leg["departureTime"]).date().isoformat(),
            "time": _dt(leg["departureTime"]).strftime("%H:%M"),
            "step": leg["instruction"]["summary"],
            "minutes": leg["duration"],
            "mode": leg["mode"]["id"],
            "from": leg.get("departurePoint", {}).get("commonName"),
            "to": leg.get("arrivalPoint", {}).get("commonName"),
            "line": (leg.get("routeOptions") or [{}])[0].get("name"),
            "line_id": ((leg.get("routeOptions") or [{}])[0].get("lineIdentifier") or {}).get("id"),
            "source": "live",
        })
    return out


def fare_text(j):
    pence = (j.get("fare") or {}).get("totalCost")
    return f"£{pence / 100:.2f}" if pence else None


def get_off_at(legs):
    """The station where the traveller leaves the last train, Tube or bus."""
    rides = [l for l in legs if l["mode"] != "walking"]
    return rides[-1]["to"] if rides else None


# ---------------------------------------------------------------- status
# ---------------------------------------------------------------- the plan
def plan(airport, terminal, landing, destination, goal=None, passport=None, bags=False,
         step_free=False, queue_min=None, own_queue_pax=0, options=3, extras=True, buffer_min=COMFORT_MIN,
         avoid_lines=None):
    """Full door-to-door plan. landing/goal are datetimes (London time).
    extras=False skips line status and latest landing (fewer TfL calls),
    used when many flights are compared at once."""
    if buffer_min < 0:
        raise ValueError("Buffer cannot be negative")
    ready, steps, _ = airside(airport, terminal, landing, passport, bags, queue_min, own_queue_pax)
    access = "noSolidStairs,noEscalators" if step_free else None
    origin = station_origin(airport, terminal)
    res, destination, matched = journey_resolved(origin, destination, date=ready.strftime("%Y%m%d"),
                      time_hhmm=ready.strftime("%H%M"), time_is="Departing", accessibility=access)
    # Only use reachable, unaffected options, including in the reverse search.
    reachable = [j for j in res.get("journeys", []) if j.get("legs") and
                 _utc(_dt(j["legs"][0]["departureTime"])) >= _utc(ready)]
    blocked = {services.identifier(line) for line in avoid_lines or []}
    reports = services.reports(sorted(set().union(*(services.line_ids(j) for j in reachable))),
                               ready.date()) if extras else {}
    blocked.update(reports.get("avoid_lines", []))
    journeys = sorted((j for j in reachable if not blocked.intersection(services.line_ids(j))),
                      key=lambda j: _utc(_dt(j["arrivalDateTime"])))[:options]
    if not journeys and reachable and blocked:
        # Ask for a different set of routes when all fastest journeys are affected.
        other, _, _ = journey_resolved(origin, destination, date=ready.strftime("%Y%m%d"),
            time_hhmm=ready.strftime("%H%M"), time_is="Departing", accessibility=access,
            journey_preference="LeastInterchange")
        candidates = [j for j in other.get("journeys", []) if j.get("legs")
                      and _utc(_dt(j["legs"][0]["departureTime"])) >= _utc(ready)]
        if extras:
            more = services.reports(sorted(set().union(*(services.line_ids(j) for j in candidates))), ready.date())
            blocked.update(more["avoid_lines"])
            reports["lines"].extend(more["lines"])
            reports["errors"].extend(more["errors"])
        journeys = sorted((j for j in candidates if not blocked.intersection(services.line_ids(j))),
                          key=lambda j: _utc(_dt(j["arrivalDateTime"])))[:options]
    if not journeys:
        return {"verdict": "No TfL journey found", "airside": steps, "options": [],
                "source": "TfL", "reason": "No usable journey returned",
                "avoided_lines": sorted(blocked), "errors": reports.get("errors", [])}

    out = []
    for letter, j in zip("ABCDEFGH", journeys):
        legs = describe_journey(j)
        arrive = _dt(j["arrivalDateTime"])
        slack = (_utc(goal) - _utc(arrive)).total_seconds() / 60 if goal else None
        out.append({"option": letter, "get_off_at": get_off_at(legs), "arrive": arrive.strftime("%H:%M"), "slack_min": None if slack is None else floor(slack),
                    "arrive_date": arrive.date().isoformat(),
                    "meets_buffer": None if slack is None else slack >= buffer_min,
                    "wait_at_station_min": floor((_utc(_dt(j["legs"][0]["departureTime"])) - _utc(ready)).total_seconds() / 60),
                    "duration": j["duration"], "fare": fare_text(j), "legs": legs})

    best = out[0]
    if not extras:
        return {"verdict": verdict(best["slack_min"], best["arrive"], goal, buffer_min), "destination_matched": matched,
            "alternative_places": res.get("alternative_places", []),
                "ready_at_station": ready.strftime("%H:%M"), "ready_date": ready.date().isoformat(), "airside": steps, "options": out}
    notes = [r for r in reports["lines"] if r.get("disrupted")]
    latest = latest_landing(airport, terminal, landing, destination, shift(goal, -buffer_min),
                            passport, bags, step_free, queue_min, own_queue_pax, blocked) if goal else None
    return {"verdict": verdict(best["slack_min"], best["arrive"], goal, buffer_min), "destination_matched": matched,
            "alternative_places": res.get("alternative_places", []),
            "ready_at_station": ready.strftime("%H:%M"), "ready_date": ready.date().isoformat(), "airside": steps,
            "options": out, "line_notes": notes, "errors": reports["errors"],
            "avoided_lines": sorted(blocked), "attribution": services.ATTRIBUTION,
            "latest_landing": latest.strftime("%H:%M") if latest else None,
            "latest_landing_date": latest.date().isoformat() if latest else None}


def verdict(slack, arrive, goal, buffer_min=COMFORT_MIN):
    if slack is None:
        return f"You reach the door at about {arrive}."
    if slack >= buffer_min:
        return f"Expected at the door {arrive}, {slack} min before {goal:%H:%M}."
    if slack >= 0:
        return f"Tight: at the door {arrive}, only {slack} min before {goal:%H:%M}."
    return f"Expected late at the door {arrive}, {-slack} min after {goal:%H:%M}."


def latest_landing(airport, terminal, landing, destination, goal, passport, bags, step_free,
                   queue_min, own_queue_pax, blocked=()):
    """Latest landing that still reaches the door by goal (one TfL call, minute search with changing queues)."""
    access = "noSolidStairs,noEscalators" if step_free else None
    try:
        res, _, _ = journey_resolved(station_origin(airport, terminal), destination, date=goal.strftime("%Y%m%d"),
                          time_hhmm=goal.strftime("%H%M"), time_is="Arriving", accessibility=access)
        must_be_at_station = max((_dt(j["legs"][0]["departureTime"]) for j in res["journeys"]
                                 if j.get("legs") and _utc(_dt(j["arrivalDateTime"])) <= _utc(goal)
                                 and not set(blocked).intersection(services.line_ids(j))), key=_utc)
    except (KeyError, ValueError):
        return None
    # Include station access walks. A two-step fixed point can miss queue peaks.
    guess = must_be_at_station.replace(second=0, microsecond=0)
    for _ in range(1440):
        try:
            ready, _, _ = airside(airport, terminal, guess, passport, bags, queue_min, own_queue_pax)
        except ValueError:
            return None
        if _utc(ready) <= _utc(must_be_at_station):
            return guess
        guess = shift(guess, -1)
    return None


# ---------------------------------------------------------------- text
def render(p):
    lines = [p["verdict"], ""]
    if p.get("destination_matched"):
        lines[1:1] = [f"Destination matched by TfL: {p['destination_matched']}"]
    for s in p["airside"]:
        lines.append(f"{s['time']}  {s['step']:<34} {s['minutes']:>3} min  [{s['source']}]")
    if p["options"]:
        best = p["options"][0]
        lines.append(f"Option {best['option']}:")
        lines.append(f"{p['ready_at_station']}  At the station, ready to board")
        for l in best["legs"]:
            lines.append(f"{l['time']}  {l['step'][:34]:<34} {l['minutes']:>3} min  [live]")
        lines.append(f"{best['arrive']}  At the door" + (f"   fare {best['fare']}" if best["fare"] else ""))
        if best.get("get_off_at"):
            lines += ["", f"Get off at {best['get_off_at']}."]
        if len(p["options"]) > 1:
            lines += ["", "Other options:"]
            for o in p["options"][1:]:
                lines.append(f"  {o['option']}: door {o['arrive']} ({o['duration']} min) via "
                             + " / ".join(l["line"] or l["mode"] for l in o["legs"] if l["mode"] != "walking"))
    if p.get("latest_landing"):
        lines += ["", f"Latest landing that still makes it: {p['latest_landing']}"]
    for n in p.get("line_notes", []):
        lines.append(f"Note: {n}")
    return "\n".join(lines)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--airport", required=True)
    ap.add_argument("--terminal", required=True)
    ap.add_argument("--land", required=True, help='"YYYY-MM-DD HH:MM" London time')
    ap.add_argument("--to", required=True, help="postcode, lat,lon or place")
    ap.add_argument("--by", help="goal time HH:MM on the landing day")
    ap.add_argument("--passport")
    ap.add_argument("--bags", action="store_true")
    ap.add_argument("--step-free", action="store_true")
    ap.add_argument("--queue", type=float, help="override the border queue (minutes)")
    a = ap.parse_args()
    land = datetime.strptime(a.land, "%Y-%m-%d %H:%M")
    goal = datetime.combine(land.date(), datetime.strptime(a.by, "%H:%M").time()) if a.by else None
    print(render(plan(a.airport.upper(), a.terminal.upper(), land, a.to, goal, a.passport,
                      a.bags, a.step_free, a.queue)))
