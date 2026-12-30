"""Reconcile Booking.com summaries against previously constructed flight schedules."""
from collections import defaultdict
from datetime import date
from functools import lru_cache
from typing import Literal
from urllib.parse import parse_qs, urlsplit
import re

from pydantic import BaseModel, ConfigDict, Field, field_validator

from air import history, timetable as tt
from air.routes import period
from air.search import BOOKING, _city_codes, task_key

SORTS = ("BEST", "CHEAPEST", "FASTEST")
CLOCK = r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$"


class Price(BaseModel):
    amount: float = Field(gt=0, allow_inf_nan=False)
    currency: str = Field(pattern="^[A-Z]{3}$")


class Quote(BaseModel):
    """Copy fields from the provider. Never infer identifiers, ticket terms or an arrival date."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    airlines: list[str] = Field(min_length=1, max_length=6)
    departure_time: str = Field(pattern=CLOCK)
    arrival_time: str = Field(pattern=CLOCK)
    stops: int = Field(ge=0, le=10)
    route_label: str | None = Field(default=None, max_length=160)
    total_price: Price
    arrival_date: date | None = None
    origin: str | None = None
    airport: str | None = None
    hub: str | None = None
    flights: list[str] = Field(default_factory=list, max_length=6)
    carrier_codes: list[str] = Field(default_factory=list, max_length=6)
    through_ticket: bool | None = None
    minimum_connection_min: int | None = Field(default=None, gt=0)
    bags_included: bool | None = None


class QuotePage(BaseModel):
    """Booking.com response for exactly one search task and sort. Omit opaque IDs."""
    model_config = ConfigDict(extra="forbid")
    task: str = Field(max_length=100)
    sort_by: Literal["BEST", "CHEAPEST", "FASTEST"] = "BEST"
    search_url: str | None = Field(default=None, max_length=4096)
    flight_offers: list[Quote] = Field(max_length=100)

    @field_validator("search_url")
    @classmethod
    def public_url(cls, url):
        if url:
            parts = urlsplit(url)
            if (parts.scheme != "https" or parts.netloc not in ("flights.booking.com", "www.booking.com")
                    or any(c.isspace() for c in url)):
                raise ValueError("Supply the public Booking.com search URL")
        return url


def airline_name(name):
    return re.sub(r"\s+(airlines?|airways)$", "", tt.plain(name))


@lru_cache(maxsize=1)
def airline_codes():
    """Use unambiguous names to reject conflicting summary carriers, never to invent flight IDs."""
    names = {r["airline_icao"]: airline_name(r["airline"])
             for r in history.rows(history.ROOT / "seats_by_airline.csv") if r["airline"]}
    codes = defaultdict(set)
    for leg in history.rows(history.ROOT / "long_haul_flights.csv"):
        prefix = leg["flight_number"][:2]
        if prefix and leg["airline_icao"] in names:
            codes[names[leg["airline_icao"]]].add(prefix)
    mapped = {k: next(iter(v)) for k, v in codes.items() if len(v) == 1}
    mapped.update({"fly dubai": "FZ", "flydubai": "FZ"})
    return mapped


CONNECTION_WARNING = ("Before booking, check whether you need to collect and re-check your luggage "
                      "and whether the airline will rebook you for free if a delay makes you miss your connection.")


def validate_multicity(page, criteria):
    """Bind the returned search to both airport pairs and both local departure dates."""
    routes = criteria["routes"]
    query = parse_qs(urlsplit(page.search_url or "").query)
    expected = dict(type="MULTISTOP", sort=page.sort_by, stops="0",
                    adults=str(criteria["passengers"]["adults"]),
                    multiStopDates="|".join(s["flight_date"] for s in routes))
    for name, endpoint in (("from", "departure"), ("to", "arrival")):
        expected[name] = "|".join(s[endpoint]["iata_code"] + ".AIRPORT" for s in routes)
    if any(query.get(k) != [v] for k, v in expected.items()):
        raise ValueError("Use the original Booking.com multi-city link for both dated nonstop legs")


def connection_match(q, criteria, schedules, search):
    """A multi-city summary reports extra stops within each leg, excluding the requested hub."""
    origin, hub, airport = (criteria[k] for k in ("origin", "transfer_airport", "arrival"))
    if (q.stops or (q.origin and q.origin != origin) or (q.hub and q.hub != hub)
            or (q.route_label and re.findall(r"\b[A-Z]{3}\b", q.route_label.upper()) != [origin, hub, airport])):
        return None
    onward = criteria["routes"][1]["flight_date"]
    carriers = [airline_codes().get(airline_name(a)) for a in q.airlines]
    matching = []
    for i, f in enumerate(schedules):
        if (f.origin != origin or f.hub != hub or f.airport != airport
                or not f.hub_departure_local or f.hub_departure_local[:10] != onward
                or f.departure_local[:10] != criteria["departure_date"]
                or f.departure_local[11:16] != q.departure_time
                or f.landing_london[11:16] != q.arrival_time
                or (q.arrival_date and str(q.arrival_date) != f.landing_london[:10])
                or search.landing_period not in ("any", period(q.arrival_time))):
            continue
        numbers = [tt.key(x) for x in re.split(r"[ ,/+]+", f.flights)]
        codes = [n[:2] for n in numbers]
        if (len(numbers) != 2 or (carriers != codes and carriers != list(dict.fromkeys(codes)))
                or (q.flights and [tt.key(n) for n in q.flights] != numbers)
                or (q.carrier_codes and q.carrier_codes != codes)):
            continue
        matching.append(i)
    return matching[0] if len(matching) == 1 else None


def show_connections(results, pricing, currency):
    """Keep indicative prices out of confirmed fare, budget and recommendation logic."""
    displayed = 0
    for result in results:
        if not result.get("hub") or result["fare"] is not None or result["status"] != "review":
            continue
        options = [q for q in pricing["quotes"] if q.get("schedule") and
                   all(result.get(k) == v for k, v in q["schedule"].items())]
        if not options:
            continue
        unit = currency.upper()
        if all(q["total_price"]["currency"] != unit for q in options):
            unit = options[0]["total_price"]["currency"]
        best = min((q for q in options if q["total_price"]["currency"] == unit),
                   key=lambda q: q["total_price"]["amount"])
        result["display_fare"] = dict(**best["total_price"], search_url=best["search_url"],
                                     provider=BOOKING, match="multi_city")
        result["connection_warning"] = CONNECTION_WARNING
        displayed += 1
    pricing["displayed_connections"] = displayed


def classify(quote, day, airport, schedules):
    """Strong identity requires dated endpoints and a unique flight sequence."""
    possible = []
    known = {airline_codes().get(airline_name(name)) for name in quote.airlines} - {None}
    for i, flight in enumerate(schedules):
        if (day != flight.departure_local[:10] or flight.airport != airport
                or quote.departure_time != flight.departure_local[11:16]
                or quote.arrival_time != flight.landing_london[11:16]
                or quote.stops != int(bool(flight.hub))
                or (quote.arrival_date and quote.arrival_date.isoformat() != flight.landing_london[:10])
                or (quote.origin and quote.origin != flight.origin)
                or (quote.airport and quote.airport != airport)
                or (quote.hub and quote.hub != flight.hub)):
            continue
        numbers = [tt.key(x) for x in re.split(r"[ ,/+]+", flight.flights)]
        if known and not known.issubset({n[:2] for n in numbers}):
            continue
        if quote.flights and [tt.key(x) for x in quote.flights] != numbers:
            continue
        if quote.carrier_codes and quote.carrier_codes != [n[:2] for n in numbers]:
            continue
        possible.append(i)
    if len(possible) != 1:
        return "possible" if possible else "unmatched", None
    index = possible[0]
    flight = schedules[index]
    if not (quote.origin and quote.airport and quote.arrival_date and (not flight.hub or quote.hub)):
        return "possible", index
    if quote.flights and len(quote.flights) == 1 + quote.stops:
        return "exact", index
    if quote.carrier_codes and len(quote.carrier_codes) == 1 + quote.stops:
        return "high_confidence", index
    return "possible", index


def timing(search, day, airport, quote):
    """Show date scenarios, never fill missing dates into the offer."""
    scenarios = []
    target = search.arrival_date or (search.departure_date if search.arrival_deadline else None)
    if not target or quote.arrival_date:
        return scenarios
    origins = _city_codes(tt.plain(search.origin))
    if not origins or len({tt.airports()[code]["tz"] for code in origins}) != 1:
        return scenarios
    for when in sorted({date.fromisoformat(day), target}):
        try:
            departure = tt.local(day + " " + quote.departure_time, origins[0])
            arrival = tt.local(str(when) + " " + quote.arrival_time, airport)
        except ValueError:
            continue
        elapsed = tt.minutes(departure, arrival)
        if elapsed > 0:
            scenarios.append(dict(if_arrival_date=str(when), elapsed_min=elapsed, target=when == target))
    return scenarios


def reconcile(search, pages, schedules, currency, coverage):
    """Keep original offers and deduplicate repeated display summaries across sorts."""
    if len(pages) > 48 or sum(len(p.flight_offers) for p in pages) > 500:
        raise ValueError("Split provider summaries into batches of up to 48 pages and 500 offers")
    tasks = {task_key(BOOKING, t["id"]): t["criteria"] for t in search.tasks([BOOKING])
             if "unsupported" not in t}
    partial = {task_key(g["provider"], g["id"]) for g in coverage["gaps"] if g["status"] == "partial"}
    valid = set(coverage["completed"]) | partial
    unique, checks, prices = {}, {}, {}
    withheld = 0
    hubs = search.shortlist()["hubs"]
    links = []
    for page in pages:
        key = page.task if page.task.startswith(BOOKING + ":") else task_key(BOOKING, page.task)
        if key not in tasks or key not in valid or (key in coverage["empty"] and page.flight_offers):
            raise ValueError("Report the matching Booking.com task and its actual result before attaching quotes")
        criteria = tasks[key]
        day, ap = criteria["departure_date"], criteria["arrival"]
        multi = "routes" in criteria
        if multi:
            validate_multicity(page, criteria)
        elif page.search_url:
            query = parse_qs(urlsplit(page.search_url).query)
            if (query.get("depart", [day]) != [day] or query.get("sort", [page.sort_by]) != [page.sort_by]
                    or any(x.split(".")[0] != ap for x in query.get("to", []))):
                raise ValueError("Booking.com search link conflicts with the selected date, sort or airport")
        checks.setdefault(key, set()).add(page.sort_by)
        if page.search_url:
            links.append(dict(task=key, sort_by=page.sort_by, url=page.search_url))
        for q in page.flight_offers:
            if ((not multi and criteria.get("non_stop_only") and q.stops) or (q.airport and q.airport != ap)
                    or (q.origin and (q.origin not in tt.airports() or not tt.matches(q.origin, search.origin)))):
                raise ValueError("Quote conflicts with the original route or nonstop filter")
            identity = (key if multi else day, ap, q.model_dump_json())
            if identity in unique:
                unique[identity]["occurrences"] += 1
                continue
            if multi:
                index = connection_match(q, criteria, schedules, search)
                if index is None:
                    continue
                grade = "multi_city"
            else:
                grade, index = classify(q, day, ap, schedules)
            match = schedules[index] if index is not None else None
            # General provider searches cannot restrict the transfer city. Do not let a
            # price summary invent a new route or identify a hub by airline alone.
            if q.stops and (q.stops != 1 or (q.hub and ap not in hubs.get(q.hub, ()))
                            or (not q.hub and not match)):
                withheld += 1
                continue
            row = dict(q.model_dump(mode="json", exclude_none=True), departure_date=day, destination=ap,
                       match=grade, occurrences=1, search_url=page.search_url,
                       candidate=match.flights if match else None,
                       time_scenarios=timing(search, day, ap, q),
                       preferred_clock=search.landing_period in ("any", period(q.arrival_time)))
            target = search.arrival_date or (search.departure_date if search.arrival_deadline else None)
            scenario = next((s for s in row["time_scenarios"] if s["target"]), None)
            row["date_check"] = "Arrival date unconfirmed" if not q.arrival_date else str(q.arrival_date)
            if multi:
                row.update(stops=1, hub=match.hub, note=CONNECTION_WARNING,
                           schedule=dict(origin=match.origin, hub=match.hub, airport=match.airport,
                                         flights=match.flights, departure_local=match.departure_local,
                                         hub_departure_local=match.hub_departure_local,
                                         landing_local=match.landing_london))
            if target and q.arrival_date and abs((q.arrival_date - target).days) > search.flex_days:
                row["date_check"] = "Outside requested arrival dates"
            elif scenario and scenario["elapsed_min"] > 1440:
                row["date_check"] = "Over 24 hours to reach target date. Check for earlier arrival"
            elif target and not q.arrival_date and not scenario and day == str(target):
                row["date_check"] = "Check arrival day and time zones"
            if q.stops > 1:
                row["note"] = "Multiple stops outside comparison scope"
            unique[identity] = row
            if grade != "exact":
                continue
            if search.checked_bags and not q.bags_included:
                row["note"] = "Checked baggage unconfirmed or excluded"
            elif q.total_price.currency != currency.upper():
                row["note"] = "Different comparison currency"
            elif match.separate_tickets:
                row["note"] = "Separate tickets require independent verification"
            elif match.hub and (q.through_ticket is not True or not q.minimum_connection_min):
                row["note"] = "Check through ticket and minimum connection"
            elif match.hub and (match.connection_min is None or match.connection_min < q.minimum_connection_min):
                row["note"] = "Insufficient or unknown connection time"
            elif index not in prices or prices[index].total_price.amount > q.total_price.amount:
                prices[index] = q
    offers = list(schedules)
    attached = 0
    for index, q in prices.items():
        original = schedules[index]
        if original.fare is None or (original.fare_scope == "party_total" and original.fare > q.total_price.amount):
            attached += 1
            offers[index] = original.model_copy(update=dict(fare=q.total_price.amount, fare_scope="party_total",
                    provider=BOOKING, minimum_connection_min=q.minimum_connection_min if original.hub else None))

    def priority(row):
        target = search.arrival_date or (search.departure_date if search.arrival_deadline else None)
        scenarios = row["time_scenarios"]
        plausible = not target or (row.get("arrival_date") == str(target) if row.get("arrival_date")
                    else any(x["target"] and x["elapsed_min"] <= 24 * 60 for x in scenarios))
        return (row["stops"] > 1, not plausible, not row["preferred_clock"], row["candidate"] is None, row["stops"],
                row["total_price"]["currency"], row["total_price"]["amount"])
    missing = {k: sorted(set(SORTS) - checks.get(k, set())) for k, c in tasks.items()
               if k in valid and k not in coverage["empty"] and (c.get("routes") or not c.get("non_stop_only"))
               and checks.get(k, set()) != set(SORTS)}
    return offers, dict(quotes=sorted(unique.values(), key=priority), pages=len(pages), searches=links, withheld=withheld,
                        returned=sum(len(p.flight_offers) for p in pages), unique_summaries=len(unique),
                        missing_sorts=missing, matched_fares=attached,
                        note="Check flight numbers, dates and baggage before booking. Multi-city prices may cover separate tickets.")
