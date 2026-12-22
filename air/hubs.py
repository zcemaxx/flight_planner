"""Flight and pickup coverage independent of the UK border and TfL registries."""
from datetime import timedelta, timezone

from air import gulf_queue, timetable as tt

# Planning allowances in minutes, not measured terminal performance. Keep the
# meeting walk separate from the walk to passport control. No UK queue model.
# Each entry contains the city and estimated walk to the border by terminal.
HUBS = {
    **{code: (city, {t: hall.walk_min for t, hall in gulf_queue.HALLS[code].items()})
       for code, city in (("DXB", "Dubai"), ("DOH", "Doha"), ("AUH", "Abu Dhabi"))},
    "HKG": ("Hong Kong", {"T1": 15}),
    "SIN": ("Singapore", {"T1": 10, "T2": 10, "T3": 15, "T4": 10}),
}
TRANSPORT = "Coming soon"
NOTE = ("Planning estimate using adjustable allowances. No live border or baggage data. "
        "Confirm the terminal and meeting point with the passenger.")


def code_for(value):
    key = tt.plain(value).replace(" ", "")
    if not key:
        return ""
    for code, (city, _) in HUBS.items():
        if key in {code.lower(), city.lower().replace(" ", ""), tt.airports()[code]["icao"].lower()}:
            return code
    return ""


def terminal_code(code, terminal):
    options = HUBS[code][1]
    token = terminal.strip().upper().replace("TERMINAL", "").strip()
    if not token or token in {"UNKNOWN", "TBC"}:
        return ""
    for name in options:
        if token in {name.upper(), name.upper().removeprefix("T")}:
            return name
    if code == "AUH" and token == "TA":
        return "A"
    raise ValueError(f"Check the arrival terminal for {code}. Choose from {list(options)} or omit if unknown.")


def pickup(airport, terminal, landing, *, checked_bags=False, taxi_min=None, assistance_min=0, egate=None,
           border_queue_min=None, exit_walk_min=None, deplane_min=None,
           border_walk_min=None, bags_ready_min=None):
    """Return a dated pickup scenario. Bag delivery runs in parallel from touchdown."""
    start = tt.local(landing, airport)
    term = terminal_code(airport, terminal)
    walks = HUBS[airport][1]
    walk = walks.get(term, max(walks.values()))
    assumptions = {}
    steps = []
    elapsed = 0

    def at(minutes):
        return (start.astimezone(timezone.utc) + timedelta(minutes=minutes)).astimezone(start.tzinfo)

    def stamp(minutes):
        return at(minutes).isoformat(timespec="minutes")

    def checked(key, value):
        if not 0 <= value <= 1440:
            raise ValueError(f"Check {key} minutes")
        return value

    def allowance(key, supplied, default):
        value = checked(key, default if supplied is None else supplied)
        assumptions[key] = value
        return value

    def add(label, duration, supplied):
        nonlocal elapsed
        when = at(elapsed)
        steps.append(dict(step=label, date=when.date().isoformat(), time=when.strftime("%H:%M"),
                          minutes=duration, source="estimate" if supplied is None else "input"))
        elapsed += duration

    add(f"Land at {airport} {term}".strip(), 0, 0)
    add("Taxi to stand", allowance("taxi_min", taxi_min, gulf_queue.TAXI_MIN), taxi_min)
    if assistance_min:
        add("Assistance", allowance("assistance_min", assistance_min, 0), assistance_min)
    add("Off the plane", allowance("deplane_min", deplane_min, gulf_queue.DEPLANE_MIN), deplane_min)
    note = NOTE
    if border_queue_min is not None:
        immigration = dict(status="override", clearance_min=border_queue_min)
        note = "Using the supplied passport control time. " + note
    elif airport in gulf_queue.HALLS:
        # Evaluate the actual border entry time in each possible hall. A
        # traveller's extra assistance changes their timing, not the crowd's.
        alternatives = []
        for candidate in ([term] if term else walks):
            minutes = walks[candidate] if border_walk_min is None else checked("border_walk_min", border_walk_min)
            estimate = gulf_queue.estimate(airport, candidate, at(elapsed + minutes), egate)
            alternatives.append((minutes, estimate))
        walk, immigration = max(alternatives, key=lambda pair: pair[0] + pair[1]["clearance_min"])
        note = "Uncalibrated estimate from historical arrivals and assumed staffing. " + note
        if airport == "AUH":
            note += " Transfer and Smart Gate use are modelled by flight and origin."
        if egate is None:
            note = "Staffed desk assumed. " + note
        if not term:
            note = f"Terminal unconfirmed. Planning for {immigration['terminal']}. " + note
    else:
        immigration = dict(status="provisional", clearance_min=20)
        note = "Provisional 20-minute passport control allowance. " + note
    if not term and immigration["status"] != "uncalibrated":
        note = "Terminal unconfirmed. Using a wider window. " + note
    add("Walk to passport control", allowance("border_walk_min", border_walk_min, walk), border_walk_min)
    add("Passport control", allowance("border_queue_min", border_queue_min, immigration["clearance_min"]),
        border_queue_min)
    if immigration["status"] == "uncalibrated":
        steps[-1].update(source="model", step="Passport control · " + immigration["channel"])
    if checked_bags:
        ready = allowance("bags_ready_min", bags_ready_min, 45)
        add("Walk to belt and collect bags", max(5, ready - elapsed), None)
    before_exit = stamp(elapsed)
    add("Customs and walk to meeting point", allowance("exit_walk_min", exit_walk_min, 10), exit_walk_min)
    # A planning cushion, not a confidence interval. Widen for unknown terminals.
    margin = 20 if term else 30
    interval = [stamp(max(0, elapsed - margin)), stamp(elapsed + margin)]
    return dict(airport=airport, terminal=term or None, terminal_confirmed=bool(term),
                timezone=str(start.tzinfo), landing_local=stamp(0), pre_exit_local=before_exit,
                pickup_local=stamp(elapsed), range_local=interval, be_there=interval[0],
                range_margin_min=margin, steps=steps, source="estimate", assumptions=assumptions,
                public_transport=TRANSPORT, immigration=immigration, note=note)
