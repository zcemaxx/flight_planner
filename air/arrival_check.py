"""Arrival check: border queue estimate for flights Claude found.

Two steps, in this order:
  1. egate_check("Chinese")        -> passport country code, eGate yes/no, which queue the traveller joins
  2. check_flights(flights, "CN")  -> for each flight option: estimated queue on arrival, and the long-haul
                                      flights landing at the same terminal within +-30 min (who is ahead of you)

Reads only local tables (no login): arrivals_10min.csv, hourly_profile.csv and flight_days.csv
(made by opensky_profile.py),
long_haul_flights.csv,
seats_by_airline.csv, seats_by_aircraft.csv, terminals.csv, egate_countries.csv.
"""
import os, re
from datetime import datetime, timedelta
from math import isfinite
from functools import lru_cache
import json
import pandas as pd

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
P = lambda name: os.path.join(BASE_DIR, name)

WINDOW_MIN = 30          # flights landing within +-30 min of yours count as "same slot"
SHOW_MAX = 3             # how many flights ahead of you to name in the summary (all are in "nearby")
LOAD_FACTOR = 0.9        # passengers = seats x load factor (1.0 = full, an upper estimate)
DEFAULT_SEATS = 150

# ---------------------------------------------------------------- queue model settings (placeholders, calibrate later)
# Staffed desks
PER_DESK_PER_HOUR = 30   # passengers one officer processes per hour
# Effective desk equivalents at full throughput. Heathrow values target 95% of
# staffed passengers waiting <=90 minutes on the 7-13 Dec 2026 profile.
# Physical desk counts remain unverified. Gatwick assumptions are unchanged.
DESKS = {
    ("LHR", "T2"): 19,
    ("LHR", "T3"): 23,
    ("LHR", "T4"): 27,
    ("LHR", "T5"): 24,
    ("LGW", "N"): 30,
    ("LGW", "S"): 15,
}
# Provisional effective throughput fractions, London local time.
NORMAL, ENHANCED, FULL = 0.70, 0.85, 1.0
EARLIEST_FULL_HOUR = 7
RESET_HOUR = 4

# eGates: capacity = gates installed x share open x passengers per gate per minute x 60
EGATES = {("LHR", "T2"): 15, ("LHR", "T3"): 15, ("LHR", "T4"): 10, ("LHR", "T5"): 24,    # ICIBI inspection, Feb 2021
          ("LGW", "N"): 25, ("LGW", "S"): 25}
#https://assets.publishing.service.gov.uk/government/uploads/system/uploads/attachment_data/file/1045688/An_inspection_of_ePassport_gates_June_2020_to_January_2021.pdf
EGATE_PER_MIN = 3        # passengers one gate clears per minute (about 20 s each)

SLOT_MIN = 10

TERMINAL_NAME = {("LGW", "N"): "Gatwick North", ("LGW", "S"): "Gatwick South",
                 ("LHR", "T2"): "Heathrow T2", ("LHR", "T3"): "Heathrow T3",
                 ("LHR", "T4"): "Heathrow T4", ("LHR", "T5"): "Heathrow T5"}


# ---------------------------------------------------------------- tables
def _read(name):
    path = P(name)
    if not os.path.exists(path):
        return pd.DataFrame()
    for enc in ("utf-8-sig", "cp1252"):
        try:
            t = pd.read_csv(path, dtype=str, keep_default_na=False, encoding=enc)
            return t.apply(lambda c: c.str.replace("\xa0", " ").str.strip())
        except UnicodeDecodeError:
            continue
    raise ValueError(f"Cannot read {name}")


_DATA = {}


def data():
    """Load all tables once."""
    if "long_haul" in _DATA:
        return _DATA
    lh = _read("long_haul_flights.csv")
    # Only flights landing in London feed the queue model. First legs to a hub (destination_icao
    # such as OMDB) are used by agent_connector.py for connections; a blank destination means London.
    if "destination_icao" in lh.columns:
        lh = lh[lh.destination_icao.str.strip().str.upper().isin(["", "EGLL", "EGKK"])].copy()
    sa, sc, term, eg = _read("seats_by_airline.csv"), _read("seats_by_aircraft.csv"), _read("terminals.csv"), \
        _read("egate_countries.csv")
    airline_seats = {(r.airline_icao.upper(), r.typecode.upper()): float(r.seats)
                     for r in sa.itertuples() if r.seats.replace(".", "", 1).isdigit()}
    type_seats = {r.typecode.upper(): float(r.seats) for r in sc.itertuples() if r.seats.replace(".", "", 1).isdigit()}
    lh["seats"] = [airline_seats.get((a, t), type_seats.get(t, DEFAULT_SEATS))
                   for a, t in zip(lh.airline_icao.str.upper(), lh.typecode.str.upper())]
    lh["minute"] = pd.to_numeric(lh.typical_arrival_local.map(_minute), errors="coerce")
    lh["airport"] = lh.terminal.map(lambda t: "LGW" if t in ("N", "S") else "LHR")
    lh["per_week"] = pd.to_numeric(lh.flights_per_week, errors="coerce").fillna(7).clip(upper=7)
    # Weekdays each flight landed in the profile week (flight_days.csv, written by opensky_profile.py).
    # Unseen flights are candidates with unconfirmed days, never confirmed departures.
    fd = _read("flight_days.csv")
    seen = {(r.callsign.upper(), r.airport): set(r.days_seen.split()) for r in fd.itertuples()} if not fd.empty else {}
    history = [seen.get((cs.upper(), ap)) for cs, ap in zip(lh.callsign, lh.airport)]
    lh["days"] = [days or set(WEEKDAYS) for days in history]
    lh["observed"] = [bool(days) for days in history]
    lh["desk"] = pd.to_numeric(lh.desk_share, errors="coerce").fillna(0.3)
    lh["key"] = lh.flight_number.map(_flight_key)
    _DATA.update(long_haul=lh, terminals=term, egate=eg)
    return _DATA


def profile():
    """hourly_profile.csv, loaded once (only needed for queue estimates)."""
    if "profile" not in _DATA:
        if not os.path.exists(P("hourly_profile.csv")):
            raise FileNotFoundError("hourly_profile.csv not found: run `python opensky_profile.py` first.")
        prof = pd.read_csv(P("hourly_profile.csv"))
        _DATA["profile"] = prof.set_index(["airport", "terminal", "weekday", "hour"]).sort_index()
    return _DATA["profile"]


def _flight_key(f):
    """'CA0847', 'ca 847' -> 'CA847'"""
    f = re.sub(r"\s", "", str(f)).upper()
    return re.sub(r"^([A-Z0-9]{2})0*(\d+)$", r"\1\2", f)


WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _minute(hhmm):
    m = re.match(r"(\d{1,2}):(\d{2})", str(hhmm))
    return int(m[1]) * 60 + int(m[2]) if m else None


# ---------------------------------------------------------------- step 1: nationality -> eGate
DEMONYMS = {
    "british": "GB", "english": "GB", "scottish": "GB", "welsh": "GB", "northern irish": "GB", "uk": "GB",
    "great britain": "GB", "britain": "GB", "england": "GB", "scotland": "GB", "wales": "GB",
    "american": "US", "usa": "US", "us": "US", "america": "US", "canadian": "CA", "australian": "AU",
    "new zealander": "NZ", "kiwi": "NZ", "japanese": "JP", "korean": "KR", "south korean": "KR",
    "singaporean": "SG", "chinese": "CN", "prc": "CN", "mainland china": "CN", "hong kong": "HK",
    "hongkonger": "HK", "hong konger": "HK", "macanese": "MO", "macau": "MO", "taiwanese": "TW",
    "indian": "IN", "pakistani": "PK", "bangladeshi": "BD", "sri lankan": "LK", "nepalese": "NP", "nepali": "NP",
    "malaysian": "MY", "thai": "TH", "vietnamese": "VN", "filipino": "PH", "filipina": "PH", "indonesian": "ID",
    "emirati": "AE", "uae": "AE", "qatari": "QA", "saudi": "SA", "saudi arabian": "SA", "kuwaiti": "KW",
    "bahraini": "BH", "omani": "OM", "jordanian": "JO", "israeli": "IL", "egyptian": "EG", "turkish": "TR",
    "turkey": "TR", "iranian": "IR", "iraqi": "IQ", "lebanese": "LB", "moroccan": "MA", "tunisian": "TN",
    "algerian": "DZ", "nigerian": "NG", "ghanaian": "GH", "kenyan": "KE", "south african": "ZA",
    "ethiopian": "ET", "rwandan": "RW", "ugandan": "UG", "tanzanian": "TZ", "zimbabwean": "ZW", "mauritian": "MU",
    "brazilian": "BR", "mexican": "MX", "argentine": "AR", "argentinian": "AR", "chilean": "CL",
    "colombian": "CO", "peruvian": "PE", "costa rican": "CR", "jamaican": "JM", "barbadian": "BB", "bajan": "BB",
    "irish": "IE", "french": "FR", "german": "DE", "dutch": "NL", "belgian": "BE", "luxembourgish": "LU",
    "spanish": "ES", "portuguese": "PT", "italian": "IT", "greek": "GR", "cypriot": "CY", "maltese": "MT",
    "austrian": "AT", "swiss": "CH", "danish": "DK", "dane": "DK", "swedish": "SE", "swede": "SE",
    "norwegian": "NO", "finnish": "FI", "finn": "FI", "icelandic": "IS", "polish": "PL", "pole": "PL",
    "czech": "CZ", "slovak": "SK", "hungarian": "HU", "romanian": "RO", "bulgarian": "BG", "croatian": "HR",
    "slovenian": "SI", "slovene": "SI", "estonian": "EE", "latvian": "LV", "lithuanian": "LT",
    "liechtensteiner": "LI", "ukrainian": "UA", "russian": "RU", "russia": "RU", "belarusian": "BY",
    "moldovan": "MD", "albanian": "AL", "serbian": "RS", "bosnian": "BA", "macedonian": "MK",
    "georgian": "GE", "armenian": "AM", "azerbaijani": "AZ", "azeri": "AZ", "kazakh": "KZ", "uzbek": "UZ",
    "vietnam": "VN", "south korea": "KR", "korea": "KR", "north korean": "KP", "iran": "IR", "taiwan": "TW",
    "czech republic": "CZ", "holland": "NL", "the netherlands": "NL", "bolivian": "BO", "venezuelan": "VE",
}


NATIONALITY = {}
for _word, _code in DEMONYMS.items():          # first entry per country is its nationality word
    NATIONALITY.setdefault(_code, " ".join(w.capitalize() for w in _word.split()) if len(_word) > 3 else None)


def to_country_code(text):
    """Nationality or country, in any common form ('Chinese', 'China', 'CN', 'UK', 'Hong Kong') -> ('CN', 'China')."""
    import pycountry
    q = re.sub(r"\s+", " ", str(text)).strip().lower().replace("citizen", "").replace("passport", "").strip()
    q = re.sub(r"^(a|an|the) ", "", q)
    if not q:
        raise ValueError("Please supply a passport country.")
    code = None
    if len(q) == 2 and pycountry.countries.get(alpha_2=q.upper()):
        code = q.upper()
    elif len(q) == 3 and pycountry.countries.get(alpha_3=q.upper()):
        code = pycountry.countries.get(alpha_3=q.upper()).alpha_2
    elif q in DEMONYMS:
        code = DEMONYMS[q]
    else:
        for c in pycountry.countries:
            names = {c.name.lower(), getattr(c, "official_name", "").lower(), getattr(c, "common_name", "").lower()}
            if q in names:
                code = c.alpha_2
                break
    if code is None:
        try:
            hits = pycountry.countries.search_fuzzy(q)
        except LookupError:
            hits = []
        if len(hits) == 1:
            code = hits[0].alpha_2
        else:
            options = ", ".join(f"{h.name} ({h.alpha_2})" for h in hits[:4])
            raise ValueError(f"Could not tell which country '{text}' means." +
                             (f" Did you mean: {options}?" if options else " Please give the country name."))
    c = pycountry.countries.get(alpha_2=code)
    return code, getattr(c, "common_name", c.name)


def egate_check(nationality, entering="United Kingdom"):
    """Step 1. Which queue does this passport use on arrival? Ask before ranking flights."""
    passport, passport_name = to_country_code(nationality)
    arrival, arrival_name = to_country_code(entering)
    eg = data()["egate"]
    rules = eg[eg.arrival_country == arrival]
    if rules.empty:
        return {"passport_country": passport, "passport_name": passport_name, "entering": arrival,
                "egate_eligible": None, "queue": "unknown",
                "note": f"No eGate data for {arrival_name} yet (only GB is covered)."}
    row = rules[rules.passport_country == passport]
    eligible = (not row.empty) and row.iloc[0].egate_eligible.lower() == "yes"
    return {"passport_country": passport, "passport_name": passport_name, "entering": arrival,
            "egate_eligible": eligible, "queue": "eGates" if eligible else "staffed desks",
            "note": ("eGates need a biometric (chip) passport; children may need to use the desks with their family. "
                     "Check gov.uk before travelling.") if eligible else
                    f"{NATIONALITY.get(passport) or passport_name} passport holders use the staffed Border Force desks."}


# ---------------------------------------------------------------- queue model
def _arrivals(airport, terminal, weekday, column):
    """Average passengers joining the queue in each 10-minute slot of the day (144 values).
    From arrivals_10min.csv; if that file is missing, each hour of hourly_profile.csv is spread evenly."""
    key = ("slots", airport, terminal, weekday, column)
    if key in _DATA:
        return _DATA[key]
    if "slot_table" not in _DATA:
        path = P("arrivals_10min.csv")
        slots = None
        if os.path.exists(path):
            slots = pd.read_csv(path).set_index(
                ["airport", "terminal", "weekday", "slot"]
            )
            if not slots.index.is_unique:
                raise ValueError("Duplicate arrival slots in arrivals_10min.csv")
            slots = slots.sort_index()
        _DATA["slot_table"] = slots
    slots = _DATA["slot_table"]
    if slots is not None:
        day = slots.loc[(airport, terminal, weekday), column]
        vals = day.reindex(range(0, 1440, SLOT_MIN)).astype(float).tolist()
    else:
        day = profile().loc[(airport, terminal, weekday), column]
        vals = [float(day.get(m // 60, float("nan"))) * SLOT_MIN / 60
                for m in range(0, 1440, SLOT_MIN)]
    _DATA[key] = vals
    return vals



DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
# Measured fraction bypassing the UK border, by (airport, terminal, queue column).
# Only apply to profiles of landed passengers, before any upstream transfer adjustment.
AIRSIDE_BYPASS = {}
BORDER_LAG_MIN = 20  # match deplaning + walk in ground/airport_walk_times.csv


class QueueUnavailable(ValueError):
    """Insufficient information for a defensible delay estimate."""


def simulate_week(landings, rates, lag, bypass, *, reset_hour=None, residuals=None):
    """Periodic fluid queue. Rates in people/min, demand in people per slot."""
    if not 0 <= bypass <= 1 or not isinstance(lag, int) or lag < 0:
        raise ValueError("Invalid border lag or bypass fraction")
    if (not landings or len(landings) != len(rates)
            or any(not isfinite(x) or x < 0 for x in landings)
            or any(not isfinite(x) or x <= 0 for x in rates)):
        raise QueueUnavailable("Incomplete arrivals or invalid capacity")
    shift, remainder = divmod(lag, SLOT_MIN)
    frac = remainder / SLOT_MIN
    n = len(landings)
    joins = [(1 - bypass) * ((1 - frac) * landings[(i - shift) % n]
                             + frac * landings[(i - shift - 1) % n]) for i in range(n)]
    load = sum(joins) / (sum(rates) * SLOT_MIN)
    if load >= 1:
        raise QueueUnavailable(f"Weekly demand is {load:.1%} of assumed capacity. "
                               "Verify staffing and airside transfers or supply a what-if queue.")
    net = [x - r * SLOT_MIN for x, r in zip(joins, rates)]
    if reset_hour is not None:
        day = 1440 // SLOT_MIN
        if not 0 <= reset_hour < 24 or n % day:
            raise ValueError("Reset requires whole days and a valid hour")
        starts = [0.0] * n
        offset = reset_hour * 60 // SLOT_MIN
        for start in range(offset, n, day):
            backlog = 0.0
            for step in range(day):
                i = (start + step) % n
                starts[i] = backlog
                backlog = max(0.0, backlog + net[i])
            if residuals is not None:
                residuals.append(backlog)
        return starts, net, load
    # With negative net weekly demand one warm-up cycle gives the periodic initial state.
    backlog = 0.0
    for delta in net:
        backlog = max(0.0, backlog + delta)
    starts = []
    for delta in net:
        starts.append(backlog)
        backlog = max(0.0, backlog + delta)
    return starts, net, load


def staffing_share(hour, utilisation):
    """Select the smallest operating tier covering typical hourly arrivals."""
    if not 0 <= hour < 24:
        raise ValueError("Expected local hour 0 to 23")
    if utilisation <= NORMAL:
        return NORMAL
    if hour < EARLIEST_FULL_HOUR or utilisation <= ENHANCED:
        return ENHANCED
    return FULL


@lru_cache(maxsize=64)
def schedule(airport, terminal, eligible, lag=BORDER_LAG_MIN, bypass=0.0):
    """Use each queue's mean hourly border arrivals across the profile week."""
    key = (airport, terminal)
    maximum = (EGATES[key] * EGATE_PER_MIN * 60 if eligible
               else DESKS[key] * PER_DESK_PER_HOUR)
    column = "egate_pax" if eligible else "desk_pax"
    counts = tuple(x for day in DAYS for x in _arrivals(airport, terminal, day, column))
    demand = [0.0] * 24
    for i, value in enumerate(counts):
        hour, minute = divmod(i * SLOT_MIN + lag, 60)
        spill = max(0, minute + SLOT_MIN - 60) / SLOT_MIN
        avg = value * (1 - bypass) / len(DAYS)
        demand[hour % 24] += avg * (1 - spill)
        demand[(hour + 1) % 24] += avg * spill
    shares = tuple(staffing_share(h, v / maximum) for h, v in enumerate(demand))
    return counts, shares, maximum


def capacity_per_hour(airport, terminal, egate_eligible, hour):
    column = "egate_pax" if egate_eligible else "desk_pax"
    bypass = AIRSIDE_BYPASS.get((airport, terminal, column), 0.0)
    _, shares, maximum = schedule(airport, terminal, egate_eligible, BORDER_LAG_MIN, bypass)
    return maximum * shares[hour]


@lru_cache(maxsize=64)
def _week(airport, terminal, eligible, lag, bypass):
    counts, shares, maximum = schedule(airport, terminal, eligible, lag, bypass)
    rates = [maximum * shares[m // 60] / 60 for _ in DAYS for m in range(0, 1440, SLOT_MIN)]
    residuals = []
    result = simulate_week(counts, rates, lag, bypass, reset_hour=RESET_HOUR, residuals=residuals)
    return (*result, rates, tuple(residuals))


def service_minutes(ahead, rates, i, offset):
    """Only people already ahead count. Follow changing capacity into the next day."""
    minutes = 0.0
    while ahead > 0:
        span = SLOT_MIN - offset
        if ahead <= rates[i] * span:
            return minutes + ahead / rates[i]
        ahead -= rates[i] * span
        minutes += span
        offset = 0
        i = (i + 1) % len(rates)
    return minutes


def queue_at(airport, terminal, weekday, minute, egate_eligible, own_queue_pax=0,
             *, bypass=None, lag=BORDER_LAG_MIN):
    """At border entry. own_queue_pax is ONLY extra demand absent from the profile."""
    if not 0 <= minute < 1440 or not isfinite(own_queue_pax) or own_queue_pax < 0:
        raise ValueError("Invalid time or passenger count")
    column = "egate_pax" if egate_eligible else "desk_pax"
    if bypass is None:
        bypass = AIRSIDE_BYPASS.get((airport, terminal, column), 0.0)
    try:
        starts, net, load, rates, residuals = _week(airport, terminal, egate_eligible, lag, bypass)
    except (OSError, KeyError, ValueError) as e:
        raise QueueUnavailable(f"{airport} {terminal} {column}: {e}") from e
    i, offset = divmod(DAYS.index(weekday) * 1440 + minute, SLOT_MIN)
    operating_day = (DAYS.index(weekday) - int(minute < RESET_HOUR * 60)) % 7
    if residuals[operating_day] > 1e-6:
        raise QueueUnavailable(f"{airport} {terminal} {column}: {residuals[operating_day]:.1f} "
                               "passengers remain at the next 04:00 reset. Review capacity.")
    queue = max(0, starts[i] + net[i] * offset / SLOT_MIN)
    ahead = queue + own_queue_pax / 2
    return {"people_ahead": round(ahead), "already_queuing": round(queue),
            "wait_min": service_minutes(ahead, rates, i, offset),
            "weekly_load": load, "bypass": bypass, "status": "uncalibrated"}


def queue_label(wait_min):
    return "under 10 min" if wait_min < 10 else f"about {int(5 * round(wait_min / 5))} min"


# ---------------------------------------------------------------- step 2: flights
def find_terminal(flight_number, airport):
    """Terminal from long_haul_flights.csv (by flight number), else terminals.csv (by airline IATA code)."""
    d = data()
    key = _flight_key(flight_number)
    row = d["long_haul"][(d["long_haul"].key == key) & (d["long_haul"].airport == airport)]
    if not row.empty:
        return row.iloc[0].terminal
    t = d["terminals"]
    if t.empty or "airline_iata" not in t.columns:
        return None
    hit = t[(t.airport == airport) & (t.airline_iata.str.upper() == key[:2])]
    return hit.iloc[0].terminal if not hit.empty else None


def nearby_long_haul(airport, terminal, minute, weekday=None, exclude=None, egate_eligible=False, window=WINDOW_MIN):
    """Long-haul flights at the same terminal landing within +-window minutes of `minute` (minutes after midnight)
    on `weekday` ('Mon'...); flights that did not land on that weekday in the profile week are left out.
    Passengers counted are those heading for the same queue as the traveller."""
    lh = data()["long_haul"]
    g = lh[(lh.airport == airport) & (lh.terminal == terminal) & lh.minute.notna() & (lh.key != exclude)].copy()
    diff = (g.minute - minute + 720) % 1440 - 720                 # minutes after yours, wrapping midnight
    g = g.assign(diff=diff)
    g = g[g["diff"].abs() <= window]
    if weekday:
        g = g.loc[[WEEKDAYS[(WEEKDAYS.index(weekday) + int((minute + offset) // 1440)) % 7] in days
                   for offset, days in zip(g["diff"], g.days)]]
    out = []
    for r in g.sort_values("diff").itertuples():
        share = r.desk if not egate_eligible else 1 - r.desk
        route = r.notes.split(";")[0].strip() if r.notes else r.origin_icao
        out.append({"flight": r.flight_number, "route": route, "aircraft": r.aircraft,
                    "usually_lands": f"{int(r.minute) // 60:02d}:{int(r.minute) % 60:02d}", "minutes_vs_you": int(r.diff),
                    "days_per_week": int(r.per_week), "passengers": int(round(r.seats * LOAD_FACTOR)),
                    "same_queue_as_you": int(round(r.seats * LOAD_FACTOR * share))})
    return out


def _describe(n, queue):
    when = (f"{-n['minutes_vs_you']} min before you" if n["minutes_vs_you"] < 0 else
            "about when you do" if n["minutes_vs_you"] == 0 else f"{n['minutes_vs_you']} min after you")
    days = "" if n["days_per_week"] >= 7 else f", flies {n['days_per_week']} days a week"
    return (f"{n['flight']} ({n['route']}, {n['aircraft']}) usually lands {n['usually_lands']}, {when}: "
            f"~{n['passengers']} passengers, ~{n['same_queue_as_you']} of them to the {queue}{days}")


def check_flights(flights, passport, sort_by="queue", top=5, window=WINDOW_MIN):
    """Step 2. flights: list of dicts from the flight search, one per option:
         {"option": "A", "flight": "CA847",            # the flight that lands in the UK (last leg)
          "arrive_airport": "LGW", "arrive_local": "2026-12-10 06:30",
          "price_gbp": 520, "duration_h": 12.5, "stops": 0,
          "terminal": "N"}                              # optional: if the search result gives it
       passport: country code (from egate_check), e.g. "CN".
       sort_by: "queue", "price" or "duration". Returns the top options with plain facts only."""
    passport = to_country_code(passport)[0]
    eg = data()["egate"]
    eligible = not eg[(eg.arrival_country == "GB") & (eg.passport_country == passport.upper())
                      & (eg.egate_eligible.str.lower() == "yes")].empty
    queue = "eGates" if eligible else "staffed desks"
    rows = []
    for f in flights:
        ap = f["arrive_airport"].upper()
        t = datetime.fromisoformat(str(f["arrive_local"]))
        minute, weekday = t.hour * 60 + t.minute, DAYS[t.weekday()]
        term = f.get("terminal") or find_terminal(f["flight"], ap)
        place = TERMINAL_NAME.get((ap, term), f"{ap} {term or '(terminal unknown)'}")
        out = {"option": f.get("option"), "flight": f["flight"], "price_gbp": f.get("price_gbp"),
               "duration_h": f.get("duration_h"), "stops": f.get("stops"), "lands": f"{place} {t:%a %H:%M}"}
        if ap not in ("LHR", "LGW") or term is None:
            out.update(est_queue="no queue data", _q=None, people_ahead=None, nearby=[],
                       summary=f"No queue estimate: {'terminal unknown' if term is None else 'airport not covered'}.")
            rows.append(out)
            continue
        border = t + timedelta(minutes=BORDER_LAG_MIN)
        try:
            q = queue_at(ap, term, DAYS[border.weekday()], border.hour * 60 + border.minute, eligible)
        except QueueUnavailable as exc:
            out.update(est_queue="unavailable", _q=None, people_ahead=None, nearby=[], summary=str(exc))
            rows.append(out)
            continue
        near = nearby_long_haul(ap, term, minute, weekday=weekday, exclude=_flight_key(f["flight"]),
                                egate_eligible=eligible, window=window)
        ahead = [n for n in near if n["minutes_vs_you"] < 0]
        after = [n for n in near if n["minutes_vs_you"] >= 0]
        people_ahead = sum(n["same_queue_as_you"] for n in ahead)
        r5 = lambda x: int(5 * round(x / 5))

        def names(lst, limit):
            lst = sorted(lst, key=lambda n: -n["same_queue_as_you"])
            text = ", ".join(f"{n['flight']} ({r5(n['same_queue_as_you'])})" for n in lst[:limit])
            return text + (f" +{len(lst) - limit} more" if len(lst) > limit else "")

        # With flights ahead: list them (the queue estimate is in est_queue). Without: give the queue estimate.
        parts = ([f"flights ahead (passengers): {names(ahead, SHOW_MAX)}"] if ahead else
                 [f"{'eGates' if eligible else 'Staffed desks'} {queue_label(q['wait_min'])}"])
        if after:
            parts.append(f"shortly after: {names(after, 2)}")
        summary = " · ".join(parts)
        out.update(est_queue=queue_label(q["wait_min"]), _q=q["wait_min"], people_ahead=people_ahead,
                   people_in_queue_ahead=q["people_ahead"],
                   nearby=near, summary=summary)
        rows.append(out)

    worst = max([r["_q"] for r in rows if r["_q"] is not None] or [0])
    key = {"price": lambda r: (r["price_gbp"] is None, r["price_gbp"] or 0),
           "duration": lambda r: (r["duration_h"] is None, r["duration_h"] or 0),
           "queue": lambda r: (r["_q"] if r["_q"] is not None else worst + 1, r["people_ahead"] or 0,
                               r["price_gbp"] or 0)}[sort_by]
    rows.sort(key=key)
    return {"passport": passport.upper(), "queue": queue, "sorted_by": sort_by,
            "flights": [{k: v for k, v in r.items() if not k.startswith("_")} for r in rows[:top]]}


@lru_cache(maxsize=1)
def profile_period():
    """Historical sample dates, independent of the requested trip date."""
    try:
        with open(P("hourly_profile_meta.json"), encoding="utf-8") as f:
            return json.load(f)["days"]
    except (OSError, ValueError, KeyError):
        return None
