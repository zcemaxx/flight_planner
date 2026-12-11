"""Weekly refresh: download recent arrivals from OpenSky and save the hourly pattern.

Run by you (with a .env file) or by GitHub Actions (with repository secrets):
    python opensky_profile.py

Output (safe to commit, no login inside):
    hourly_profile.csv       average international arrivals per airport, terminal, weekday and hour
    hourly_profile_meta.json when it was made, which days it covers, coverage figures

The planner notebook only reads these files, so it never needs the OpenSky login.
OpenSky data is for non-commercial research and education. Raw downloads stay in
opensky_cache/, which .gitignore keeps off GitHub.
"""
import json
import os
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd
import requests

import math

try:
    import airportsdata                 # open airport database: ICAO code -> country, latitude, longitude
    AIRPORT_DB = airportsdata.load("ICAO")
    AIRPORT_COUNTRY = {k: v["country"] for k, v in AIRPORT_DB.items()}
except ImportError:
    raise SystemExit("Missing package: run  py -m pip install -r requirements.txt")

# All files live next to this script, wherever it is run from
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

try:                                   # local runs read .env; GitHub Actions sets the variables itself
    from dotenv import load_dotenv
    load_dotenv(os.path.join(BASE_DIR, ".env"))                    # air/.env, if any
    load_dotenv(os.path.join(os.path.dirname(BASE_DIR), ".env"))   # project-root .env
except ImportError:
    pass

# ---------------------------------------------------------------- settings
OPENSKY_CLIENT_ID = os.environ.get("OPENSKY_CLIENT_ID", "")          # never type the value here
OPENSKY_CLIENT_SECRET = os.environ.get("OPENSKY_CLIENT_SECRET", "")
TOKEN_URL = "https://auth.opensky-network.org/auth/realms/opensky-network/protocol/openid-connect/token"
API_URL = "https://opensky-network.org/api"

AIRPORTS = {"LHR": "EGLL", "LGW": "EGKK"}   # our code -> ICAO code used by OpenSky
N_DAYS = 7                                    # last N full days, ending yesterday
LONDON = ZoneInfo("Europe/London")
CACHE_DIR = os.path.join(BASE_DIR, "opensky_cache")
FLIGHT_DAYS_CSV = os.path.join(BASE_DIR, "flight_days.csv")   # weekdays each long-haul flight landed (output)

# Origins whose passengers do not pass UK border control: UK (EG) and Ireland (EI, Common Travel Area)
NO_BORDER_ORIGIN_PREFIXES = ("EG", "EI")
DEFAULT_SEATS = 150        # any flight whose aircraft type is unknown or has no seat row
LOAD_FACTOR = 0.9          # share of seats filled; 1.0 = full planes (upper estimate). Not yet calibrated.
ARRIVAL_COUNTRY = "GB"                        # eGate rules of the country being entered

TERMINALS_CSV = os.path.join(BASE_DIR, "terminals.csv")
SPLIT_CSV = os.path.join(BASE_DIR, "split_routes.csv")
DESK_SHARE_CSV = os.path.join(BASE_DIR, "desk_share_by_origin.csv")
SEATS_AIRCRAFT_CSV = os.path.join(BASE_DIR, "seats_by_aircraft.csv")
SEATS_AIRLINE_CSV = os.path.join(BASE_DIR, "seats_by_airline.csv")
LONG_HAUL_CSV = os.path.join(BASE_DIR, "long_haul_flights.csv")     # flight-by-flight detail, matched by callsign
LONG_HAUL_COLUMNS = ["callsign", "flight_number", "airline_icao", "origin_icao", "distance_km",
                     "typical_arrival_local", "terminal",
                     "aircraft", "typecode", "desk_share", "flights_per_week", "source", "accessed", "notes"]
AIRLINE_SEAT_COLUMNS = ["airline_icao", "airline", "typecode", "aircraft", "seats", "source", "accessed", "notes"]
# OpenSky aircraft database (icao24 -> typecode). Download from https://opensky-network.org/aircraft-database
# and save it here under this name. It is large, so .gitignore keeps it off GitHub.
AIRCRAFT_DB_CSV = os.path.join(BASE_DIR, "aircraft_database.csv")
EGATE_CSV = os.path.join(BASE_DIR, "egate_countries.csv")
PROFILE_CSV = os.path.join(BASE_DIR, "hourly_profile.csv")
META_JSON = os.path.join(BASE_DIR, "hourly_profile_meta.json")
SLOT_CSV = os.path.join(BASE_DIR, "arrivals_10min.csv")      # same as the hourly profile, in 10-minute slots
SLOT_MIN = 10


# ---------------------------------------------------------------- OpenSky download
_token = {"value": None, "expires": 0}


def get_token():
    """OAuth2 client-credentials token; tokens expire after about 30 minutes, so refresh early."""
    if _token["value"] and time.time() < _token["expires"] - 60:
        return _token["value"]
    if not (OPENSKY_CLIENT_ID and OPENSKY_CLIENT_SECRET):
        raise RuntimeError("OPENSKY_CLIENT_ID / OPENSKY_CLIENT_SECRET not set (.env file or repository secrets).")
    r = requests.post(TOKEN_URL, data={"grant_type": "client_credentials",
                                       "client_id": OPENSKY_CLIENT_ID,
                                       "client_secret": OPENSKY_CLIENT_SECRET}, timeout=30)
    r.raise_for_status()
    body = r.json()
    _token.update(value=body["access_token"], expires=time.time() + body.get("expires_in", 1800))
    return _token["value"]


def fetch_arrivals(airport_icao, day):
    """All flights that landed at airport_icao on one UTC day. Cached to disk."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    path = os.path.join(CACHE_DIR, f"arrivals_{airport_icao}_{day.isoformat()}.json")
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    begin = int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp())
    r = requests.get(f"{API_URL}/flights/arrival",
                     params={"airport": airport_icao, "begin": begin, "end": begin + 86400},
                     headers={"Authorization": f"Bearer {get_token()}"}, timeout=60)
    if r.status_code == 404:          # no flights found
        flights = []
    elif r.status_code == 429:
        raise RuntimeError("OpenSky credit limit reached; try again later.")
    else:
        r.raise_for_status()
        flights = r.json()
    with open(path, "w") as f:
        json.dump(flights, f)
    return flights


def download_days(n_days=N_DAYS):
    """Last n full UTC days, ending yesterday (OpenSky updates flights overnight)."""
    yesterday = datetime.now(timezone.utc).date() - timedelta(days=1)
    return [yesterday - timedelta(days=i) for i in range(n_days)][::-1]


# ---------------------------------------------------------------- terminals
def read_table(path):
    """Read a CSV saved as UTF-8 (with or without BOM) or as Excel's older Windows encoding."""
    for enc in ("utf-8-sig", "cp1252"):
        try:
            df = pd.read_csv(path, dtype=str, keep_default_na=False, encoding=enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValueError(f"Cannot read {path}: save it as 'CSV UTF-8' in Excel.")
    df.columns = df.columns.str.strip()
    for col in df.columns:                      # drop non-breaking spaces copied from web pages
        df[col] = df[col].str.replace("\xa0", " ").str.strip()
    return df


def load_terminal_tables():
    terminals = read_table(TERMINALS_CSV)
    split_routes = read_table(SPLIT_CSV) if os.path.exists(SPLIT_CSV) else \
        pd.DataFrame(columns=["airport", "airline_icao", "origin_icao", "terminal"])
    terminals = terminals[terminals.airline_icao != ""]      # rows still missing a code are skipped
    return terminals, split_routes


def make_terminal_lookup(terminals, split_routes):
    main = {(r.airport, r.airline_icao): r.terminal for r in terminals.itertuples()}
    split = {(r.airport, r.airline_icao, r.origin_icao): r.terminal for r in split_routes.itertuples()}

    def assign(airport, airline, origin):
        return split.get((airport, airline, origin)) or main.get((airport, airline), "unknown")
    return assign


# ---------------------------------------------------------------- who goes where at the border
def make_share_lookup():
    """Share of a flight's passengers who need a staffed desk, from desk_share_by_origin.csv.

    Taken from the most specific matching row:
    (airport, country) > (any airport, country) > (airport, EGATE/OTHER) > (any, EGATE/OTHER)
    > (airport, *) > (any, *).

    Connecting passengers are NOT removed: every passenger is assumed to enter the UK.
    A separate connecting-ratio model (connecting_ratio.csv) is planned but not applied yet.
    """
    shares = read_table(DESK_SHARE_CSV)
    egate = read_table(EGATE_CSV)
    eligible = set(egate[(egate.arrival_country == ARRIVAL_COUNTRY)
                         & (egate.egate_eligible.str.lower() == "yes")].passport_country)
    table = {(r.arrival_airport, r.origin): r for r in shares.itertuples()}

    def lookup(airport, country):
        group = "EGATE" if country in eligible else ("OTHER" if country else "*")
        keys = [(airport, country), ("*", country), (airport, group), ("*", group), (airport, "*"), ("*", "*")]
        for k in keys:
            row = table.get(k)
            if row is not None and row.desk_share != "":
                return float(row.desk_share)
        return 0.0
    return lookup


# ---------------------------------------------------------------- passengers per flight
def distance_km(origin_icao, arrival_icao):
    """Great-circle distance between two airports, or None if either is unknown."""
    a, b = AIRPORT_DB.get(origin_icao), AIRPORT_DB.get(arrival_icao)
    if not a or not b:
        return None
    la1, lo1, la2, lo2 = map(math.radians, (a["lat"], a["lon"], b["lat"], b["lon"]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * 6371 * math.asin(math.sqrt(h))


def load_aircraft_types(path=AIRCRAFT_DB_CSV):
    """icao24 -> typecode from the OpenSky aircraft database. Empty if the file is not there."""
    if not os.path.exists(path):
        print("Note: aircraft_database.csv not found, so aircraft types come only from long_haul_flights.csv.")
        return {}
    with open(path, encoding="utf-8", errors="replace") as f:
        header = f.readline()
    quote = "'" if header.lstrip().startswith("'") else '"'      # newer OpenSky files quote with '
    db = pd.read_csv(path, usecols=lambda c: c.strip("'\" ").lower() in ("icao24", "typecode"),
                     dtype=str, quotechar=quote, keep_default_na=False, on_bad_lines="skip",
                     encoding="utf-8", encoding_errors="replace")
    db.columns = [c.strip("'\" ").lower() for c in db.columns]
    db = db[(db.icao24 != "") & (db.typecode != "")]
    return dict(zip(db.icao24.str.lower().str.strip(), db.typecode.str.upper().str.strip()))


def make_aircraft_seat_lookup():
    """typecode -> typical seats, from seats_by_aircraft.csv."""
    t = read_table(SEATS_AIRCRAFT_CSV)
    return {r.typecode.upper(): float(r.seats) for r in t.itertuples() if r.seats != ""}


def make_airline_seat_lookup():
    """(airline_icao, typecode) -> seats, from seats_by_airline.csv: one row per airline and aircraft type,
    e.g. CES, B77W, 300 (the airline's own layout, e.g. from aerolopa). Rows with no seats are ignored."""
    if not os.path.exists(SEATS_AIRLINE_CSV):
        return {}
    t = read_table(SEATS_AIRLINE_CSV)
    if "typecode" not in t.columns:
        print("Note: seats_by_airline.csv is in an older format (no typecode column) and is not used. "
              "It now needs one row per airline and aircraft type.")
        return {}
    out = {}
    for r in t.itertuples():
        if r.airline_icao and r.typecode and r.seats != "":
            out[(r.airline_icao.upper(), r.typecode.upper())] = float(r.seats)
    return out


def make_flight_lookup():
    """callsign -> {typecode, desk_share, terminal, origin_icao, airline_icao} from long_haul_flights.csv. Empty cells are ignored.
    Seats are not taken from here: they come from seats_by_airline.csv for the flight's airline and aircraft type."""
    if not os.path.exists(LONG_HAUL_CSV):
        return {}
    t = read_table(LONG_HAUL_CSV)
    if "seats" in t.columns and (t["seats"] != "").any():
        print("Note: the seats column in long_haul_flights.csv is no longer used. Put each airline's seats per "
              "aircraft type in seats_by_airline.csv; the flight row only needs the typecode.")
    out = {}
    for r in t.itertuples():
        cs = r.callsign.replace(" ", "").upper()
        if not cs:
            continue
        num = lambda v: float(v) if v != "" else None
        out[cs] = {"desk_share": num(getattr(r, "desk_share", "")),
                   "terminal": getattr(r, "terminal", "") or None, "typecode": (getattr(r, "typecode", "") or "").upper(),
                   "origin_icao": (getattr(r, "origin_icao", "") or "").upper(),
                   "airline_icao": (getattr(r, "airline_icao", "") or "").upper()}
    return out


# ---------------------------------------------------------------- processing
def process_flights(raw, airport, assign_terminal, share_lookup,
                    aircraft_types=None, aircraft_seats=None, airline_seats=None, flight_rows=None):
    """raw: list of OpenSky flight dicts for one airport. Returns a per-flight DataFrame."""
    df = pd.DataFrame(raw)
    if df.empty:
        return df
    df["callsign"] = df["callsign"].fillna("").str.replace(" ", "").str.upper()
    df["airline_icao"] = df["callsign"].str[:3]
    df["origin"] = df["estDepartureAirport"].fillna("")
    # OpenSky only estimates the origin (often missing or wrong where it has few receivers, e.g. China).
    # For flights listed in long_haul_flights.csv, the origin in your row is used instead.
    flight_rows = flight_rows or {}
    # For flights listed in long_haul_flights.csv, the airline code in your row is used instead of the
    # callsign prefix (some airlines broadcast a callsign prefix that is not their ICAO code, e.g. APO7578 = Air Peace APK).
    row_airline = df["callsign"].map(lambda c: flight_rows.get(c, {}).get("airline_icao", ""))
    df["airline_icao"] = row_airline.where(row_airline != "", df["airline_icao"])
    row_origin = df["callsign"].map(lambda c: flight_rows.get(c, {}).get("origin_icao", ""))
    df["origin_source"] = df["origin"].map(lambda o: "OpenSky estimate" if o else "unknown")
    df.loc[row_origin != "", "origin_source"] = "flight row"
    df["origin"] = row_origin.where(row_origin != "", df["origin"])
    df["crosses_border"] = ~df["origin"].str.startswith(NO_BORDER_ORIGIN_PREFIXES)
    df["terminal"] = [assign_terminal(airport, a, o) for a, o in zip(df.airline_icao, df.origin)]
    df["origin_country"] = df["origin"].map(AIRPORT_COUNTRY).fillna("")
    df["desk_share"] = [share_lookup(airport, c) for c in df.origin_country]
    # flight-level rows (long_haul_flights.csv) override terminal and desk share where filled
    rows = df["callsign"].map(flight_rows)
    row_terminal = rows.map(lambda r: r["terminal"] if isinstance(r, dict) else None)
    row_desk = rows.map(lambda r: r["desk_share"] if isinstance(r, dict) else None)
    df.loc[row_terminal.notna(), "terminal"] = row_terminal[row_terminal.notna()]
    df.loc[row_desk.notna(), "desk_share"] = row_desk[row_desk.notna()].astype(float)
    arrival_icao = AIRPORTS[airport]
    df["distance_km"] = [distance_km(o, arrival_icao) for o in df.origin]

    # Step 1, which aircraft type flew:
    #   a. aircraft database: icao24 -> typecode (the actual aircraft that day; catches aircraft swaps)
    #   b. long_haul_flights.csv: callsign -> typecode (the scheduled aircraft)
    # Step 2, how many seats:
    #   a. seats_by_airline.csv: this airline's layout of that type (e.g. CES B77W = 300, from aerolopa)
    #   b. seats_by_aircraft.csv: typical layout of that type
    #   c. DEFAULT_SEATS
    # (distance_km is kept for information only; it does not set seats.)
    aircraft_types, aircraft_seats = aircraft_types or {}, aircraft_seats or {}
    airline_seats = airline_seats or {}
    db_type = df.get("icao24", pd.Series("", index=df.index)).fillna("").str.lower().map(aircraft_types).fillna("")
    row_type = rows.map(lambda r: r["typecode"] if isinstance(r, dict) else "").fillna("")
    df["typecode"] = db_type.where(db_type != "", row_type)
    df["type_source"] = "unknown"
    df.loc[row_type != "", "type_source"] = "flight row"
    df.loc[db_type != "", "type_source"] = "aircraft database"
    airline_type_seats = pd.Series([airline_seats.get((a, t)) for a, t in zip(df.airline_icao, df.typecode)],
                                   index=df.index, dtype="float")
    type_seats = df["typecode"].map(aircraft_seats).astype("float")
    df["seat_source"] = "default"
    df.loc[type_seats.notna(), "seat_source"] = "typical for type"
    df.loc[airline_type_seats.notna(), "seat_source"] = "airline's own layout"
    seats = airline_type_seats.fillna(type_seats).fillna(DEFAULT_SEATS)
    df["pax"] = seats * LOAD_FACTOR
    # all passengers assumed to enter the UK (connecting ratio not applied yet)
    df["desk_pax"] = df["pax"] * df["desk_share"]
    df["egate_pax"] = df["pax"] * (1 - df["desk_share"])
    landed = pd.to_datetime(df["lastSeen"], unit="s", utc=True).dt.tz_convert(LONDON)
    df["local_date"], df["hour"], df["weekday"] = landed.dt.date, landed.dt.hour, landed.dt.strftime("%a")
    df["slot"] = (landed.dt.hour * 60 + landed.dt.minute) // SLOT_MIN * SLOT_MIN   # minutes after midnight
    df["airport"] = airport
    return df


def hourly_profile(flights):
    """Average international arrivals per (airport, terminal, weekday, hour):
    flights, and passengers heading for staffed desks and for eGates."""
    intl = flights[flights.crosses_border & (flights.terminal != "unknown")]
    per_day = intl.groupby(["airport", "terminal", "local_date", "weekday", "hour"]) \
                  .agg(flights=("hour", "size"), desk_pax=("desk_pax", "sum"), egate_pax=("egate_pax", "sum")) \
                  .reset_index()
    full = []
    for (ap, term), g in per_day.groupby(["airport", "terminal"]):
        days = flights[flights.airport == ap][["local_date", "weekday"]].drop_duplicates()
        grid = days.merge(pd.DataFrame({"hour": range(24)}), how="cross")   # zero-arrival hours count too
        grid["airport"], grid["terminal"] = ap, term
        full.append(grid.merge(g, how="left", on=["airport", "terminal", "local_date", "weekday", "hour"])
                        .fillna({"flights": 0, "desk_pax": 0, "egate_pax": 0}))
    prof = pd.concat(full).groupby(["airport", "terminal", "weekday", "hour"])[["flights", "desk_pax", "egate_pax"]] \
                          .mean().rename(columns={"flights": "avg_flights"})
    prof["desk_pax"], prof["egate_pax"] = prof.desk_pax.round(), prof.egate_pax.round()
    prof["passengers"] = prof.desk_pax + prof.egate_pax
    prof["avg_flights"] = prof.avg_flights.round(2)
    return prof.sort_index()


def slot_profile(flights):
    """Average passengers heading for staffed desks and eGates per (airport, terminal, weekday, 10-minute slot).
    Used by arrival_check.py to count the people already queuing when a flight lands."""
    intl = flights[flights.crosses_border & (flights.terminal != "unknown")]
    per_day = intl.groupby(["airport", "terminal", "local_date", "weekday", "slot"]) \
                  .agg(desk_pax=("desk_pax", "sum"), egate_pax=("egate_pax", "sum")).reset_index()
    full = []
    for (ap, term), g in per_day.groupby(["airport", "terminal"]):
        days = flights[flights.airport == ap][["local_date", "weekday"]].drop_duplicates()
        grid = days.merge(pd.DataFrame({"slot": range(0, 1440, SLOT_MIN)}), how="cross")   # empty slots count too
        grid["airport"], grid["terminal"] = ap, term
        full.append(grid.merge(g, how="left", on=["airport", "terminal", "local_date", "weekday", "slot"])
                        .fillna({"desk_pax": 0, "egate_pax": 0}))
    prof = pd.concat(full).groupby(["airport", "terminal", "weekday", "slot"])[["desk_pax", "egate_pax"]].mean()
    return prof.round(1).sort_index()


def coverage(flights):
    """How much of the data was usable. Aim for a small 'unknown terminal' share."""
    out = {}
    for ap, g in flights.groupby("airport"):
        intl = g[g.crosses_border]
        unknown = intl[intl.terminal == "unknown"]
        out[ap] = {"arrivals": int(len(g)), "no_border_dropped": int(len(g) - len(intl)),
                   "unknown_origin": int((intl.origin_country == "").sum()),
                   "origin_sources": {k: round(float(v), 3) for k, v in intl.origin_source.value_counts(normalize=True).items()},
                   "avg_pax_per_flight": round(float(intl.pax.mean()), 1) if len(intl) else 0,
                   "seats_from_aircraft_type": round(float((intl.seat_source == "aircraft type").mean()), 3) if len(intl) else 0,
                   "seat_sources": {k: round(float(v), 3) for k, v in intl.seat_source.value_counts(normalize=True).items()},
                   "type_sources": {k: round(float(v), 3) for k, v in intl.type_source.value_counts(normalize=True).items()},
                   "types_to_add": intl[(intl.typecode != "") & (intl.seat_source == "default")]
                                       .typecode.value_counts().head(10).to_dict(),
                   "desk_share_of_entering": round(intl.desk_pax.sum() / max(intl.desk_pax.sum() + intl.egate_pax.sum(), 1), 3),
                   "international": int(len(intl)), "unknown_terminal": int(len(unknown)),
                   "unknown_share": round(len(unknown) / max(len(intl), 1), 3),
                   "airlines_to_add": unknown.airline_icao.value_counts().head(10).to_dict()}
    return out


# ---------------------------------------------------------------- starter list for seats_by_airline.csv
def write_airline_starter(top=40):
    """Add airline + aircraft type pairs to seats_by_airline.csv, with empty seats for you to fill (e.g. from aerolopa).

    Two sources, both without OpenSky credits:
      1. for every flight in long_haul_flights.csv, however rarely it operates: the typecode in its row, plus every
         aircraft type the aircraft database shows actually flew it in the cached days (e.g. both A388 and B77W)
      2. the top most common pairs among all cached arrivals (types from the aircraft database or your flight rows)
    Existing rows and values are kept. An old flights_per_week column is dropped.
    """
    aircraft_types, flight_rows = load_aircraft_types(), make_flight_lookup()

    # 1. pairs from long_haul_flights.csv: the row's typecode ...
    flights_by_pair = {}
    for cs, r in flight_rows.items():
        if r.get("typecode"):
            flights_by_pair.setdefault((cs[:3], r["typecode"]), set()).add(cs)

    # ... plus every type the aircraft database shows on those flights; and 2. counts for the most common pairs
    files = [os.path.join(CACHE_DIR, f) for f in os.listdir(CACHE_DIR)] if os.path.isdir(CACHE_DIR) else []
    pairs = []
    for path in files:
        with open(path) as f:
            for fl in json.load(f):
                origin = fl.get("estDepartureAirport") or ""
                if origin.startswith(NO_BORDER_ORIGIN_PREFIXES):
                    continue
                cs = (fl.get("callsign") or "").replace(" ", "").upper()
                db_type = aircraft_types.get((fl.get("icao24") or "").lower(), "")
                if cs in flight_rows and db_type:
                    flights_by_pair.setdefault((cs[:3], db_type), set()).add(cs)
                t = db_type or flight_rows.get(cs, {}).get("typecode", "")
                if cs and t:
                    pairs.append((cs[:3], t))
    from_flights = sorted(flights_by_pair)
    from_cache = list(pd.Series(pairs).value_counts().head(top).index) if pairs else []

    wanted = from_flights + [p for p in from_cache if p not in set(from_flights)]
    if not wanted:
        raise SystemExit("No aircraft types known yet: add aircraft_database.csv, or typecodes in long_haul_flights.csv.")
    names, type_names = {}, {}
    if os.path.exists(TERMINALS_CSV):
        t = read_table(TERMINALS_CSV)
        if "airline" in t.columns:
            names = dict(zip(t.airline_icao, t.airline))
    if os.path.exists(SEATS_AIRCRAFT_CSV):
        a = read_table(SEATS_AIRCRAFT_CSV)
        type_names = dict(zip(a.typecode.str.upper(), a.aircraft))
    long_haul = set(from_flights)
    def note(pair):
        if pair not in long_haul:
            return ""
        cs = sorted(flights_by_pair[pair])
        return "from long_haul_flights.csv: " + ", ".join(cs[:5]) + (f" and {len(cs) - 5} more" if len(cs) > 5 else "")
    new = pd.DataFrame([{"airline_icao": a, "airline": names.get(a, ""), "typecode": t,
                         "aircraft": type_names.get(t, ""), "seats": "", "source": "", "accessed": "",
                         "notes": note((a, t))}
                        for a, t in wanted], columns=AIRLINE_SEAT_COLUMNS)
    old = read_table(SEATS_AIRLINE_CSV) if os.path.exists(SEATS_AIRLINE_CSV) else new.iloc[0:0]
    if "typecode" not in old.columns:
        raise SystemExit("seats_by_airline.csv is in the older format: replace it with the new template first.")
    old = old.drop(columns=[c for c in ["flights_per_week"] if c in old.columns])
    key = lambda d: d.airline_icao.str.upper() + "|" + d.typecode.str.upper()
    added = new[~key(new).isin(set(key(old)))]
    merged = pd.concat([old, added], ignore_index=True)
    merged = merged[AIRLINE_SEAT_COLUMNS + [c for c in merged.columns if c not in AIRLINE_SEAT_COLUMNS]].fillna("")
    merged.to_csv(SEATS_AIRLINE_CSV, index=False, encoding="utf-8-sig")
    return merged, len(added), int(added.notes.str.startswith("from long_haul_flights.csv").sum())


# ---------------------------------------------------------------- starter list for long_haul_flights.csv
def write_flight_starter(min_per_week=3, min_km=0):
    """Add regular international flights from the cached days to long_haul_flights.csv, longest first.

    A flight is 'regular' if its callsign lands at least min_per_week times a week. min_km (optional, your choice)
    leaves out flights from closer than that. For each it fills callsign, a guessed flight number, airline, origin,
    distance, usual landing time (London), terminal and, if aircraft_database.csv is present, the aircraft type.
    Every landing counts towards 'per week', whatever origin OpenSky estimated; the origin is the most common valid
    airport seen (the full mix is in notes), or empty if none was valid. Flights with an unknown origin are listed
    first, because min_km cannot be checked for them.
    The aircraft type is
    that flew it most often (the mix is in notes). Empty typecodes on existing rows are filled the same way.
    Existing rows are kept. Uses only opensky_cache/ (no OpenSky credits).
    """
    files = [os.path.join(CACHE_DIR, f) for f in os.listdir(CACHE_DIR)] if os.path.isdir(CACHE_DIR) else []
    if not files:
        raise SystemExit("No cached flights yet: run  py opensky_profile.py  first.")
    assign = make_terminal_lookup(*load_terminal_tables())
    aircraft_types = load_aircraft_types()
    type_names = {}
    if os.path.exists(SEATS_AIRCRAFT_CSV):
        a = read_table(SEATS_AIRCRAFT_CSV)
        type_names = dict(zip(a.typecode.str.upper(), a.aircraft))
    recs = []
    for path in files:
        icao = os.path.basename(path).split("_")[1]
        ap = {v: k for k, v in AIRPORTS.items()}.get(icao, icao)
        with open(path) as f:
            for fl in json.load(f):
                origin, cs = fl.get("estDepartureAirport") or "", (fl.get("callsign") or "").replace(" ", "").upper()
                if not cs:
                    continue
                t = datetime.fromtimestamp(fl["lastSeen"], timezone.utc).astimezone(LONDON)
                # every landing is kept, whatever origin OpenSky estimated (it is often missing or wrong)
                recs.append({"airport": ap, "callsign": cs, "origin": origin, "arrival_icao": icao,
                             "valid": origin in AIRPORT_DB, "minutes": t.hour * 60 + t.minute,
                             "type": aircraft_types.get((fl.get("icao24") or "").lower(), "")})
    df = pd.DataFrame(recs)
    if df.empty:
        raise SystemExit("No matching arrivals in the cache.")
    weeks = max(len(files) / len(AIRPORTS) / 7, 1e-9)
    iata = {}
    if os.path.exists(TERMINALS_CSV):
        t = read_table(TERMINALS_CSV)
        if "airline_iata" in t.columns:
            iata = dict(zip(t.airline_icao, t.airline_iata))
    rows = []
    for (ap, cs), g in df.groupby(["airport", "callsign"]):
        per_week = len(g) / weeks
        if per_week < min_per_week:
            continue
        valid = g[g.valid]
        origin = valid.origin.mode().iloc[0] if len(valid) else ""
        if origin.startswith(NO_BORDER_ORIGIN_PREFIXES):
            continue                                   # mostly a UK/Irish flight: no border control
        km = distance_km(origin, g.arrival_icao.iloc[0]) if origin else None
        if km is not None and km < min_km:
            continue
        origins_seen = ", ".join(f"{o or 'none'} {n}" for o, n in g.origin.value_counts().items())
        m = int(g.minutes.median())
        airline, digits = cs[:3], cs[3:]
        flight_number = iata.get(airline, "") + digits if digits.isdigit() and iata.get(airline) else ""
        # aircraft type: the type that flew this callsign most often in the cached days
        types = g.type[g.type != ""].value_counts()
        typecode = types.index[0] if len(types) else ""
        mix = ", ".join(f"{t} {n}/{len(g)}" for t, n in types.items()) if len(types) else ""
        rows.append({"callsign": cs, "flight_number": flight_number, "airline_icao": airline, "origin_icao": origin,
                     "distance_km": round(km) if km is not None else "",
                     "typical_arrival_local": f"{m // 60:02d}:{m % 60:02d}", "terminal": assign(ap, airline, origin),
                     "aircraft": type_names.get(typecode, ""), "typecode": typecode, "desk_share": "",
                     "flights_per_week": round(per_week), "source": "", "accessed": "",
                     "notes": "; ".join(x for x in [
                         ap,
                         "flight number guessed from callsign, check it" if flight_number
                         else "callsign differs from flight number, look it up",
                         f"aircraft seen: {mix}" if mix else "aircraft type unknown: fill typecode",
                         f"OpenSky origins: {origins_seen}" if len(g.origin.unique()) > 1 or not origin else "",
                         "origin unknown: fill origin_icao" if not origin else ""] if x)})
    new = pd.DataFrame(rows, columns=LONG_HAUL_COLUMNS)
    # one row per callsign: if a callsign shows up at both airports, keep the airport where it lands most
    new = new.sort_values("flights_per_week", ascending=False).drop_duplicates("callsign")
    new["_km"] = pd.to_numeric(new.distance_km, errors="coerce")
    new = new.sort_values(["_km", "flights_per_week"], ascending=False, na_position="first").drop(columns="_km")
    old = read_table(LONG_HAUL_CSV) if os.path.exists(LONG_HAUL_CSV) else new.iloc[0:0]
    if "distance_km" not in old.columns:
        old["distance_km"] = ""
    seen = df[df.type != ""].groupby("callsign").type.agg(lambda x: x.value_counts().index[0]).to_dict()
    if "typecode" in old.columns:
        for i, r in old.iterrows():                   # fill typecode for existing rows that lack it
            if r.typecode == "" and r.callsign in seen:
                old.at[i, "typecode"] = seen[r.callsign]
                if "aircraft" in old.columns and r.get("aircraft", "") == "":
                    old.at[i, "aircraft"] = type_names.get(seen[r.callsign], "")
    for i, r in old.iterrows():                       # fill distance for existing rows that lack it
        if r.distance_km == "" and r.get("origin_icao", ""):
            ap_icao = AIRPORTS.get(str(r.get("notes", ""))[:3], "EGLL")
            km = distance_km(r.origin_icao, ap_icao)
            old.at[i, "distance_km"] = str(round(km)) if km is not None else ""
    merged = pd.concat([old, new[~new.callsign.isin(set(old.callsign))]], ignore_index=True)
    merged = merged[LONG_HAUL_COLUMNS + [c for c in merged.columns if c not in LONG_HAUL_COLUMNS]].fillna("")
    merged.to_csv(LONG_HAUL_CSV, index=False, encoding="utf-8-sig")
    return merged, len(merged) - len(old)


# ---------------------------------------------------------------- main
def write_flight_days(days, fetch=fetch_arrivals):
    """For every callsign in long_haul_flights.csv: on which weekdays it landed in the cached days.
    Weekday is the London date of landing. Saved to flight_days.csv for arrival_check.py."""
    callsigns = set(make_flight_lookup())
    seen = {}
    for ap, icao in AIRPORTS.items():
        for d in days:
            for x in fetch(icao, d):
                cs = (x.get("callsign") or "").replace(" ", "").upper()
                if cs in callsigns and x.get("lastSeen"):
                    wd = datetime.fromtimestamp(x["lastSeen"], LONDON).strftime("%a")
                    seen.setdefault((cs, ap), []).append(wd)
    order = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    rows = [{"callsign": cs, "airport": ap, "landings": len(wds),
             "days_seen": " ".join(w for w in order if w in set(wds))}
            for (cs, ap), wds in sorted(seen.items())]
    table = pd.DataFrame(rows, columns=["callsign", "airport", "landings", "days_seen"])
    table.to_csv(FLIGHT_DAYS_CSV, index=False)
    return table, len(callsigns - {r["callsign"] for r in rows})


def build_profile(n_days=N_DAYS, fetch=fetch_arrivals):
    days = download_days(n_days)
    assign = make_terminal_lookup(*load_terminal_tables())
    shares = make_share_lookup()
    aircraft_types, aircraft_seats = load_aircraft_types(), make_aircraft_seat_lookup()
    airline_seats = make_airline_seat_lookup()
    flight_rows = make_flight_lookup()
    flights = pd.concat([process_flights(fetch(icao, d), ap, assign, shares,
                                         aircraft_types, aircraft_seats, airline_seats, flight_rows)
                         for ap, icao in AIRPORTS.items() for d in days], ignore_index=True)
    profile = hourly_profile(flights)
    profile.to_csv(PROFILE_CSV)
    slot_profile(flights).to_csv(SLOT_CSV)
    flight_days, not_seen = write_flight_days(days, fetch)
    meta = {"generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "days": [days[0].isoformat(), days[-1].isoformat()],
            "passengers_per_flight": "aircraft type from the OpenSky aircraft database, else long_haul_flights.csv; "
                                     "seats from seats_by_airline.csv (airline + type), else seats_by_aircraft.csv, "
                                     "else default seats",
            "default_seats": DEFAULT_SEATS,
            "load_factor": LOAD_FACTOR,
            "assumptions": ["desk_share_by_origin.csv", "egate_countries.csv", "seats_by_aircraft.csv",
                            "seats_by_airline.csv", "long_haul_flights.csv"],
            "connecting_ratio": "not applied: all passengers assumed to enter the UK",
            "source": "OpenSky Network (opensky-network.org), aggregated hourly counts",
            "flight_days": {"flights_seen": len(flight_days), "long_haul_flights_not_seen": not_seen},
            "coverage": coverage(flights)}
    with open(META_JSON, "w") as f:
        json.dump(meta, f, indent=2)
    return profile, meta


REQUIRED_FILES = ["terminals.csv", "split_routes.csv", "desk_share_by_origin.csv", "egate_countries.csv",
                  "seats_by_aircraft.csv", "seats_by_airline.csv"]


def check_files():
    missing = [f for f in REQUIRED_FILES if not os.path.exists(os.path.join(BASE_DIR, f))]
    if missing:
        raise SystemExit("Missing in the project folder: " + ", ".join(missing) +
                         "\nCopy them from the latest project zip, then run this again.")


if __name__ == "__main__":
    import sys
    check_files()
    if "--starter-flights" in sys.argv:
        min_km = float(sys.argv[sys.argv.index("--min-km") + 1]) if "--min-km" in sys.argv else 0
        table, added = write_flight_starter(min_km=min_km)
        print(f"long_haul_flights.csv: {added} new flights added ({len(table)} in total). "
              "Check the typecodes (filled from the aircraft database where known), add desk_share if known, "
              "then run  py opensky_profile.py")
        raise SystemExit
    if "--starter-airlines" in sys.argv:
        table, added, from_long_haul = write_airline_starter()
        print(f"seats_by_airline.csv: {added} new rows added, {from_long_haul} of them from long_haul_flights.csv "
              f"({len(table)} in total). "
              "Fill seats for each airline and aircraft type (e.g. from aerolopa), then run  py opensky_profile.py")
        raise SystemExit
    profile, meta = build_profile()
    print(f"Saved {os.path.basename(PROFILE_CSV)}: {len(profile)} rows, days {meta['days'][0]} to {meta['days'][1]}")
    fd = meta["flight_days"]
    print(f"Saved {os.path.basename(FLIGHT_DAYS_CSV)}: landing weekdays for {fd['flights_seen']} long-haul flights "
          f"({fd['long_haul_flights_not_seen']} in long_haul_flights.csv not seen in these days: treated as daily)")
    for ap, c in meta["coverage"].items():
        print(f"{ap}: {c['international']} international arrivals, {c['unknown_share']:.0%} unknown terminal, "
              f"{c['desk_share_of_entering']:.0%} of entering passengers sent to staffed desks, "
              f"{c['avg_pax_per_flight']:.0f} passengers per flight on average")
        print("   origin from:", {k: f"{v:.0%}" for k, v in c["origin_sources"].items()})
        print("   aircraft type from:", {k: f"{v:.0%}" for k, v in c["type_sources"].items()})
        print("   seats taken from:", {k: f"{v:.0%}" for k, v in c["seat_sources"].items()})
        if c["types_to_add"]:
            print("   aircraft types to add to seats_by_aircraft.csv:", c["types_to_add"])
        if c["airlines_to_add"]:
            print("   add to terminals.csv:", c["airlines_to_add"])
