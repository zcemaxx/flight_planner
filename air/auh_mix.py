"""AUH passenger mix scenarios. Inputs are aggregate assumptions, never eligibility rules."""
import csv
from collections import Counter, defaultdict
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent
FLIGHTS = ROOT / "auh_flight_transfers.csv"
ORIGINS = ROOT / "auh_origin_channels.csv"


class Arrival(NamedTuple):
    minute: int  # Monday 00:00 = 0
    flight: str
    origin: str  # ICAO as used in the route catalogue
    callsign: str
    passengers: float


def shares(path, keys, column):
    result = {}
    with path.open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            key = tuple(row[k].strip().upper() for k in keys)
            value = float(row[column])
            if not all(key) or key in result or not 0 <= value <= 1:
                raise ValueError(f"Invalid or duplicate {column} for {key}")
            result[key] = value
    if not result:
        raise ValueError(f"Empty {path.name}")
    return result


def queues(arrivals, lag, slot_min, default_transfer):
    """Remove transfers once, then partition local entrants between the two queues."""
    transfers = shares(FLIGHTS, ("flight_number", "origin_icao"), "connect_share")
    desks = shares(ORIGINS, ("origin_icao",), "desk_share")
    n = 7 * 1440 // slot_min
    staffed, gates = [0.] * n, [0.] * n
    total = connecting = 0.
    fallback = 0
    for x in arrivals:
        key = x.flight, x.origin
        if key not in transfers or (x.origin,) not in desks:
            fallback += 1
        bypass = x.passengers * transfers.get(key, default_transfer)
        entrants = x.passengers - bypass
        desk = entrants * desks.get((x.origin,), .5)
        i = ((x.minute + lag) // slot_min) % n
        staffed[i] += desk
        gates[i] += entrants - desk
        total += x.passengers
        connecting += bypass
    if not total or total <= connecting:
        raise ValueError("No AUH border demand")
    share = sum(staffed) / (total - connecting)
    return staffed, gates, dict(transfer_share=round(connecting / total, 6),
                                desk_share=round(share, 6), egate_share=round(1 - share, 6),
                                mix_fallback_count=fallback,
                                mix_basis="Weekly passenger-weighted scenario by flight and origin")


def scenario(arrivals, departures, target):
    """Generate editable starting assumptions for one sample, without any network calls."""
    from air import opensky_profile as op
    from air.arrival_check import DAYS
    # Use recurring departures as a relative bank signal. Missing data is not zero transfers.
    banks = []
    for r in departures:
        if r.hub_icao != "OMAA" or not op.is_passenger_flight(r.callsign, r.typecode):
            continue
        country = op.AIRPORT_COUNTRY.get(r.destination_icao)
        if not country or country == "AE":
            continue
        h, m = map(int, r.typical_departure_local.split(":"))
        for d in r.days_seen.split():
            banks.append((DAYS.index(d) * 1440 + h * 60 + m, country, r.airline_icao))

    weights, by_origin = Counter(), Counter()
    opportunities = defaultdict(list)
    carriers = {}
    for x in arrivals:
        key = x.flight, x.origin
        # Network prefix survives wet leases. Aircraft capacity still uses the actual operator.
        carrier = x.callsign[:3]
        carriers[key] = carrier
        country = op.AIRPORT_COUNTRY.get(x.origin)
        score = sum(1 if op_code == carrier else .1 for t, dest, op_code in banks
                    if dest != country and 60 <= (t - x.minute) % 10080 <= 240)
        opportunities[key].append(score)
        weights[key] += x.passengers
        by_origin[x.origin] += 1

    odds = {}
    for key, scores in opportunities.items():
        # OAG's historical Etihad share seeds the relative odds. Others are assumptions.
        prior = {"ETD": .77, "ADY": .25}.get(carriers[key], .10)
        score = sum(scores) / len(scores)
        odds[key] = prior / (1 - prior) * (.75 + .50 * score / (score + 10))

    # One multiplier preserves relative odds and reconciles the passenger-weighted airport total.
    def rate(key, scale):
        return 1 - 1 / (1 + scale * odds[key])

    low, high = 0., 1.
    goal = sum(weights.values()) * target
    if not weights or not 0 < target < 1:
        raise ValueError("Expected a nonempty sample and a transfer target between 0 and 1")
    while sum(w * rate(k, high) for k, w in weights.items()) < goal:
        high *= 2
    for _ in range(60):
        mid = (low + high) / 2
        if sum(w * rate(k, mid) for k, w in weights.items()) < goal:
            low = mid
        else:
            high = mid
    flights = [dict(flight_number=k[0], origin_icao=k[1], origin=op.iata_code(k[1]),
                    connect_share=round(rate(k, high), 8), basis="scenario",
                    network_icao=carriers[k], onward_score=round(sum(v) / len(v), 2))
               for k, v in sorted(opportunities.items())]
    # A narrow sensitivity band around 50/50. Frequency is a proxy for repeat travel only.
    origins = [dict(origin_icao=o, origin=op.iata_code(o), desk_share=.45 if n >= 21 else .55 if n < 7 else .50,
                    basis="frequency scenario", weekly_arrivals=n)
               for o, n in sorted(by_origin.items())]
    return flights, origins


if __name__ == "__main__":
    # Write candidates separately so regeneration cannot erase a manually reviewed assumption.
    from air import gulf_queue as q, opensky_profile as op
    if not q._auh_events():
        raise SystemExit("The dated AUH event file is required for scenario generation")
    arrivals = q._auh_arrivals()
    flights, origins = scenario(arrivals, op.read_table(ROOT / "hub_departures.csv").itertuples(),
                                q._profiles()[1]["AUH"])
    for path, table in ((FLIGHTS, flights), (ORIGINS, origins)):
        dest = path if not path.exists() else path.with_suffix(".candidate.csv")
        with dest.open("x", newline="", encoding="utf-8") as f:
            out = csv.DictWriter(f, fieldnames=list(table[0]))
            out.writeheader()
            out.writerows(table)
        print(dest.name, len(table))
