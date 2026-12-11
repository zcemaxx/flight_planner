"""
Ground plan: from landing to the door, with a verdict against the goal time.

  landing → off the plane → walk to border → queue (arrival_check) → bags
          → walk to the airport station → TfL journey (live) → exit nearest the destination

Each step carries a source label so the answer can say how sure it is:
  live       TfL journey planner / line status
  model      border queue from arrival_check (OpenSky profile)
  estimate   airside walking and bag times from data/airport_walk_times.csv

Usage:
  python ground_plan.py --airport LHR --terminal T3 --land "2026-12-10 07:05" \
      --to "SE1 9RA" --by 10:00 --passport China --bags
"""
import argparse
import math
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "air"))   # arrival_check.py lives in ../air

import tfl_api as tfl                           # noqa: E402

COMFORT_MIN = 15          # slack at or above this: "comfortable"; 0 to 15: "tight"
BAG_AFTER_BORDER_MIN = 5  # walk from border to belt, if bags are already out
WALK_LEG_IGNORE_MIN = 10  # TfL's first walk from the station point is already in our airside times

_csv = HERE / "data" / "airport_walk_times.csv"
AIRSIDE = pd.read_csv(_csv if _csv.exists() else HERE / "airport_walk_times.csv").set_index(["airport", "terminal"])


# ---------------------------------------------------------------- airside
def border_queue(airport, terminal, at, passport, own_queue_pax=0):
    """Minutes in the border queue if you reach it at datetime `at`. Uses arrival_check."""
    try:
        import arrival_check as ac
        eligible = ac.egate_check(passport)["egate_eligible"] if passport else False
        q = ac.queue_at(airport, terminal, at.strftime("%a"), at.hour * 60 + at.minute,
                        bool(eligible), own_queue_pax)
        return round(q["wait_min"]), ("eGates" if eligible else "staffed desks"), "model"
    except Exception as e:                       # profile files missing etc.
        return 15, "border", f"estimate (queue model unavailable: {type(e).__name__})"


def airside(airport, terminal, landing, passport=None, bags=False, queue_min=None, own_queue_pax=0):
    """Timeline from landing to standing at the airport station."""
    a = AIRSIDE.loc[(airport, terminal)]
    steps, t = [], landing

    def add(label, minutes, source):
        nonlocal t
        start = t
        t = t + timedelta(minutes=float(minutes))
        steps.append({"time": start.strftime("%H:%M"), "step": label, "minutes": round(float(minutes)),
                      "source": source})

    steps.append({"time": landing.strftime("%H:%M"), "step": f"Land at {airport} {terminal}",
                  "minutes": 0, "source": "input"})
    add("Off the plane", a.deplane_min, "estimate")
    add("Walk to the border", a.walk_to_border_min, "estimate")
    if queue_min is None:
        queue_min, queue_type, src = border_queue(airport, terminal, t, passport, own_queue_pax)
    else:
        queue_type, src = "border", "input"
    add(f"Border queue ({queue_type})", queue_min, src)
    if bags:
        ready = landing + timedelta(minutes=float(a.bags_ready_after_landing_min))
        wait = max(BAG_AFTER_BORDER_MIN, (ready - t).total_seconds() / 60)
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
    return datetime.fromisoformat(s[:19])


def transit_legs(journey):
    """Legs that are not walks, plus the final walk (kept: it reaches the door)."""
    legs = journey["legs"]
    if legs and legs[0]["mode"]["id"] == "walking" and legs[0]["duration"] <= WALK_LEG_IGNORE_MIN:
        legs = legs[1:]
    return legs


def describe_journey(j):
    legs = transit_legs(j)
    out = []
    for leg in legs:
        out.append({
            "time": _dt(leg["departureTime"]).strftime("%H:%M"),
            "step": leg["instruction"]["summary"],
            "minutes": leg["duration"],
            "mode": leg["mode"]["id"],
            "from": leg.get("departurePoint", {}).get("commonName"),
            "to": leg.get("arrivalPoint", {}).get("commonName"),
            "to_naptan": leg.get("arrivalPoint", {}).get("naptanId"),
            "to_latlon": (leg.get("arrivalPoint", {}).get("lat"), leg.get("arrivalPoint", {}).get("lon")),
            "line": (leg.get("routeOptions") or [{}])[0].get("name"),
            "line_id": ((leg.get("routeOptions") or [{}])[0].get("lineIdentifier") or {}).get("id"),
            "source": "live",
        })
    return out


def fare_text(j):
    pence = (j.get("fare") or {}).get("totalCost")
    return f"£{pence / 100:.2f}" if pence else None


# ---------------------------------------------------------------- exit advice
def _km(a, b):
    (la1, lo1), (la2, lo2) = a, b
    x = math.radians(lo2 - lo1) * math.cos(math.radians((la1 + la2) / 2))
    y = math.radians(la2 - la1)
    return 6371 * math.hypot(x, y)


def exit_advice(legs, step_free=False):
    """Exit at the last station nearest the destination, with walk minutes from the platform."""
    rides = [l for l in legs if l["mode"] != "walking"]
    if not rides or not rides[-1]["to_naptan"]:
        return None
    last, dest = rides[-1], legs[-1]["to_latlon"]
    try:
        import station_guide as sg
        plats = sg.guide(last["to_naptan"], step_free)
    except Exception as e:
        return {"note": f"No station layout for {last['to']} ({type(e).__name__})"}
    line = (last["line"] or "").split()[0].lower()
    plats = [p for p in plats if line and p["platform"].lower().startswith(line)] or plats
    exits = [e for p in plats for e in p["exits"]]
    if not exits:
        return None
    if dest[0] and all(e.get("lat") for e in exits):
        best = min(exits, key=lambda e: _km((e["lat"], e["lon"]), dest))
        why = "nearest your destination"
    else:
        best = min(exits, key=lambda e: e["minutes"])
        why = "quickest from the platform"
    return {"station": last["to"], "exit": best["exit"], "minutes": best["minutes"],
            "step_free": best["step_free"], "why": why, "route": best["route"], "source": "live layout"}


# ---------------------------------------------------------------- status
def line_notes(legs, day):
    ids = sorted({l["line_id"] for l in legs if l.get("line_id") and l["mode"] != "walking"})
    if not ids:
        return []
    d = day.strftime("%Y-%m-%d")
    d_next = (day + timedelta(days=1)).strftime("%Y-%m-%d")   # TfL rejects start == end (400)
    rows, failed = [], []
    for lid in ids:
        try:
            rows += (tfl.line_status([lid]) if day.date() == datetime.now().date()
                     else tfl.line_status([lid], start=d, end=d_next))
        except Exception as e:
            failed.append(f"{lid} ({getattr(e, 'status', type(e).__name__)})")
    notes = [f"No TfL status for: {', '.join(failed)}"] if failed else []
    for r in rows:
        for s in r.get("lineStatuses", []):
            if s.get("statusSeverity") != 10:           # 10 = Good Service
                notes.append(f"{r['name']}: {s.get('statusSeverityDescription')}"
                             + (f" ({s['reason'][:140]})" if s.get("reason") else ""))
    return notes


# ---------------------------------------------------------------- the plan
def plan(airport, terminal, landing, destination, goal=None, passport=None, bags=False,
         step_free=False, queue_min=None, own_queue_pax=0, options=3, extras=True):
    """Full door-to-door plan. landing/goal are datetimes (London time).
    extras=False skips exit advice, line status and latest landing (fewer TfL calls),
    used when many flights are compared at once."""
    ready, steps, _ = airside(airport, terminal, landing, passport, bags, queue_min, own_queue_pax)
    access = "noSolidStairs,noEscalators" if step_free else None
    origin = station_origin(airport, terminal)
    res = tfl.journey(origin, destination, date=ready.strftime("%Y%m%d"),
                      time_hhmm=ready.strftime("%H%M"), time_is="Departing", accessibility=access)
    journeys = sorted(res.get("journeys", []), key=lambda j: j["arrivalDateTime"])[:options]
    if not journeys:
        return {"verdict": "No TfL journey found", "airside": steps, "options": []}

    out = []
    for letter, j in zip("ABCDEFGH", journeys):
        legs = describe_journey(j)
        arrive = _dt(j["arrivalDateTime"])
        slack = (goal - arrive).total_seconds() / 60 if goal else None
        out.append({"option": letter, "arrive": arrive.strftime("%H:%M"), "slack_min": None if slack is None else round(slack),
                    "duration": j["duration"], "fare": fare_text(j), "legs": legs})

    best = out[0]
    if not extras:
        return {"verdict": verdict(best["slack_min"], best["arrive"], goal),
                "ready_at_station": ready.strftime("%H:%M"), "airside": steps, "options": out}
    for o in out:
        o["exit"] = exit_advice(o["legs"], step_free)
    notes = line_notes([l for o in out for l in o["legs"]], ready)
    return {"verdict": verdict(best["slack_min"], best["arrive"], goal),
            "ready_at_station": ready.strftime("%H:%M"), "airside": steps,
            "options": out, "line_notes": notes,
            "latest_landing": latest_landing(airport, terminal, landing, destination, goal, passport,
                                             bags, step_free, queue_min, own_queue_pax) if goal else None}


def verdict(slack, arrive, goal):
    if slack is None:
        return f"You reach the door at about {arrive}."
    if slack >= COMFORT_MIN:
        return f"You'll make it: at the door {arrive}, {slack} min before {goal:%H:%M}."
    if slack >= 0:
        return f"Tight: at the door {arrive}, only {slack} min before {goal:%H:%M}."
    return f"You'll be late: at the door {arrive}, {-slack} min after {goal:%H:%M}."


def latest_landing(airport, terminal, landing, destination, goal, passport, bags, step_free,
                   queue_min, own_queue_pax):
    """Latest landing that still reaches the door by goal (one TfL call, queue re-estimated once)."""
    access = "noSolidStairs,noEscalators" if step_free else None
    try:
        res = tfl.journey(station_origin(airport, terminal), destination, date=goal.strftime("%Y%m%d"),
                          time_hhmm=goal.strftime("%H%M"), time_is="Arriving", accessibility=access)
        j = max(res["journeys"], key=lambda j: j["startDateTime"])
    except Exception:
        return None
    legs = j["legs"]
    first = legs[1] if legs[0]["mode"]["id"] == "walking" and legs[0]["duration"] <= WALK_LEG_IGNORE_MIN else legs[0]
    must_be_at_station = _dt(first["departureTime"])
    guess = landing
    for _ in range(2):                                    # airside time depends on the queue at that hour
        ready, _, _ = airside(airport, terminal, guess, passport, bags, queue_min, own_queue_pax)
        guess = must_be_at_station - (ready - guess)
    return guess.strftime("%H:%M")


# ---------------------------------------------------------------- text
def render(p):
    lines = [p["verdict"], ""]
    for s in p["airside"]:
        lines.append(f"{s['time']}  {s['step']:<34} {s['minutes']:>3} min  [{s['source']}]")
    if p["options"]:
        best = p["options"][0]
        lines.append(f"Option {best['option']}:")
        lines.append(f"{p['ready_at_station']}  At the station, ready to board")
        for l in best["legs"]:
            lines.append(f"{l['time']}  {l['step'][:34]:<34} {l['minutes']:>3} min  [live]")
        lines.append(f"{best['arrive']}  At the door" + (f"   fare {best['fare']}" if best["fare"] else ""))
        ex = best.get("exit")
        if ex and ex.get("exit"):
            sf = "step-free" if ex["step_free"] else "has stairs/escalators"
            lines += ["", f"At {ex['station']}: use {ex['exit']}, {ex['minutes']} min from the platform "
                          f"({ex['why']}, {sf})."]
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
