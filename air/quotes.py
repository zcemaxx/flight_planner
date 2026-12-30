"""Match provider quotes against dated schedules without treating a quote as a ticket."""
from collections import defaultdict
from datetime import date
from functools import lru_cache
from typing import Literal
from urllib.parse import parse_qs, urlsplit
import re

from pydantic import BaseModel, ConfigDict, Field, model_validator

from air import history, timetable as tt
from air.routes import period
from air.search import BOOKING, PUBLISHED, TRIP, Provider, _city_codes, provider_name, task_key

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
    hub_arrival_local: str | None = Field(default=None, max_length=16)
    hub_departure_local: str | None = Field(default=None, max_length=16)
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
    """One response for a named task. Preserve both local departure dates for connections."""
    model_config = ConfigDict(extra="forbid")
    task: str = Field(max_length=128)
    provider: Provider | None = None
    leg_dates: list[date] = Field(default_factory=list, max_length=2)
    stop_scope: Literal["legs", "journey"] = "legs"
    sort_by: Literal["BEST", "CHEAPEST", "FASTEST"] = "BEST"
    search_url: str | None = Field(default=None, max_length=4096)
    flight_offers: list[Quote] = Field(max_length=100)

    @property
    def source(self):
        prefix, _, _ = self.task.rpartition(":")
        return provider_name(prefix) if prefix else self.provider

    @property
    def key(self):
        return task_key(self.source, self.task.rpartition(":")[2])

    @model_validator(mode="after")
    def check_source(self):
        if not self.source or self.source == PUBLISHED or (self.provider and self.provider != self.source):
            raise ValueError("The quote provider must match its commercial search task")
        url = self.search_url
        if url:
            parts = urlsplit(url)
            host = parts.hostname or ""
            if (parts.scheme != "https" or not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", host)
                    or parts.netloc.lower() != host or "\\" in url or any(c.isspace() for c in url)):
                raise ValueError("Supply the provider's public HTTPS search page")
            if self.source == BOOKING and host not in ("flights.booking.com", "www.booking.com"):
                raise ValueError("Supply the public Booking.com search URL")
            if self.source == "Expedia" and not re.fullmatch(
                    r"(?:www\.)?expedia\.(?:com|[a-z]{2}|(?:com|co)\.[a-z]{2})", host):
                raise ValueError("Supply the Expedia search URL")
            if self.source == TRIP and host != "trip.com" and not host.endswith(".trip.com"):
                raise ValueError("Supply the Trip.com search URL")
        return self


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
    mapped.update({"juneyao": "HO", "fly dubai": "FZ", "flydubai": "FZ"})
    return mapped


CONNECTION_WARNING = ("Before booking, check whether you need to collect and re-check your luggage "
                      "and whether the airline will rebook you for free if a delay makes you miss your connection.")


def validate_multicity(page, criteria):
    """Bind the returned search to both airport pairs and both local departure dates."""
    routes = criteria["routes"]
    dates = [s["flight_date"] for s in routes]
    if page.leg_dates and [d.isoformat() for d in page.leg_dates] != dates:
        raise ValueError("Provider leg dates differ from the targeted journey")
    query = parse_qs(urlsplit(page.search_url or "").query)
    # Some multi-city links encode the complete request. Validate that evidence
    # whenever present, regardless of the provider or host tool.
    if "multiStopDates" not in query and query.get("type") != ["MULTISTOP"]:
        if page.flight_offers and not page.leg_dates:
            raise ValueError("Supply both local departure dates shown by the provider")
        return
    if page.stop_scope != "legs":
        raise ValueError("This multi-city link specifies nonstop legs")
    expected = dict(type="MULTISTOP", sort=page.sort_by, stops="0",
                    adults=str(criteria["passengers"]["adults"]),
                    multiStopDates="|".join(s["flight_date"] for s in routes))
    for name, endpoint in (("from", "departure"), ("to", "arrival")):
        expected[name] = "|".join(s[endpoint]["iata_code"] + ".AIRPORT" for s in routes)
    if any(query.get(k) != [v] for k, v in expected.items()):
        raise ValueError("Use the original multi-city link for both dated nonstop legs")


def connection_match(q, criteria, schedules, search, page):
    """Differentiate a nonstop pair from a through search reporting one total stop."""
    origin, hub, airport = (criteria[k] for k in ("origin", "transfer_airport", "arrival"))
    if (q.stops != int(page.stop_scope == "journey")
            or (not q.route_label and not (q.origin and q.hub and q.airport))
            or (q.origin and q.origin != origin) or (q.hub and q.hub != hub)
            or (q.route_label and re.findall(r"\b[A-Z]{3}\b", q.route_label.upper()) != [origin, hub, airport])):
        return None
    onward = criteria["routes"][1]["flight_date"]
    carriers = [airline_codes().get(airline_name(a)) for a in q.airlines]
    matching = {}
    for i, f in enumerate(schedules):
        if (f.origin != origin or f.hub != hub or f.airport != airport
                or not f.hub_departure_local or f.hub_departure_local[:10] != onward
                or f.departure_local[:10] != criteria["departure_date"]
                or f.departure_local[11:16] != q.departure_time
                or f.landing_london[11:16] != q.arrival_time
                or (q.hub_arrival_local and q.hub_arrival_local != f.hub_arrival_local)
                or (q.hub_departure_local and q.hub_departure_local != f.hub_departure_local)
                or (q.arrival_date and str(q.arrival_date) != f.landing_london[:10])
                or search.landing_period not in ("any", period(q.arrival_time))):
            continue
        numbers = [tt.key(x) for x in re.split(r"[ ,/+]+", f.flights)]
        codes = [n[:2] for n in numbers]
        if (len(numbers) != 2 or (carriers != codes and carriers != list(dict.fromkeys(codes))
                                 and not ((q.flights or q.carrier_codes) and len(carriers) == len(codes)
                                          and all(c is None or c == n for c, n in zip(carriers, codes))))
                or (q.flights and [tt.key(n) for n in q.flights] != numbers)
                or (q.carrier_codes and q.carrier_codes != codes)):
            continue
        # Two sellers may have different ticket terms on the same physical flights.
        identity = (tuple(numbers), f.departure_local, f.hub_arrival_local, f.hub_departure_local, f.landing_london)
        matching.setdefault(identity, i)
    return next(iter(matching.values())) if len(matching) == 1 else None


def direct_match(q, criteria, flight, search):
    """Require positive carrier and route evidence for a schedule-only direct quote."""
    if (flight is None or flight.hub or q.stops or q.hub or not criteria.get("non_stop_only")
            or search.landing_period not in ("any", period(q.arrival_time))):
        return False
    endpoints = [flight.origin, flight.airport]
    if q.route_label:
        if re.findall(r"\b[A-Z]{3}\b", q.route_label.upper()) != endpoints:
            return False
    elif [q.origin, q.airport] != endpoints:
        return False
    return [airline_codes().get(airline_name(a)) for a in q.airlines] == [tt.key(flight.flights)[:2]]


def compare_fares(results, pricing, currency, search, coverage, offers):
    """Group by journey before comparing like-for-like quotes. Keep unpriced sources visible."""
    sources = [p for p in search.reports()[0] if p != PUBLISHED]
    statuses = {task_key(g["provider"], g["id"]): g["status"] for g in coverage["gaps"]}
    links = {v["task"]: v["url"] for v in pricing["searches"]}
    comparisons = []
    shown = 0
    for row in results:
        if row.get("landing_preference_match") is False or row["status"] not in ("review", "eligible"):
            continue
        if row.get("hub"):
            route = next((r for r in search.fare_routes if r.matches(row["origin"], row["hub"], row["airport"],
                          row["departure_local"], row.get("hub_departure_local"))), None)
            if not route:
                continue
            query = route.task_id
        else:
            query = search.query_id(row["departure_local"][:10], "direct", row["airport"])
            if query not in search.fare_direct:
                continue
        options = []
        for q in pricing["quotes"]:
            if q.get("schedule") and all(row.get(k) == v for k, v in q["schedule"].items()):
                options.append(dict(**q["total_price"], provider=q["provider"], match=q["match"],
                                    search_url=q["search_url"], bags_included=q.get("bags_included"),
                                    through_ticket=q.get("through_ticket")))
        for offer in offers:
            source = offer.provider or (sources[0] if len(sources) == 1 else None)
            if (source not in sources or offer.fare is None or offer.fare_scope != "party_total"
                    or offer.origin != row["origin"] or offer.airport != row["airport"]
                    or offer.hub != row.get("hub") or offer.flights != row["flights"]
                    or offer.departure_local != row["departure_local"] or offer.landing_london != row["landing_local"]
                    or offer.hub_departure_local != row.get("hub_departure_local")
                    or offer.hub_arrival_local != row.get("hub_arrival_local")):
                continue
            options.append(dict(provider=source, amount=offer.fare, currency=currency.upper(), match="itinerary",
                                search_url=offer.source_url, through_ticket=False if offer.separate_tickets else None))
        # Never compare different currencies, baggage terms or ticket conditions as equivalent.
        options.sort(key=lambda q: (q["currency"] != currency.upper(), q["currency"], q["amount"]))
        by_terms = {}
        for q in options:
            terms = (q["currency"], q.get("bags_included"), q.get("through_ticket"))
            by_terms.setdefault((q["provider"], terms), q)
        prices = list(by_terms.values())
        same_terms = len({t for _, t in by_terms}) == 1
        comparable = same_terms and (not search.checked_bags or prices[0].get("bags_included") is True)
        if comparable and len(prices) > 1:
            for q in prices:
                q["lowest_quote"] = q["amount"] == prices[0]["amount"]
        for provider in sources:
            if any(q["provider"] == provider for q in prices):
                continue
            key = task_key(provider, query)
            status = "pending" if key in coverage["pending"] else statuses.get(key, "no_match")
            prices.append(dict(provider=provider, status=status, search_url=links.get(key)))
        if not prices:
            continue
        comparisons.append(dict(flights=row["flights"], origin=row["origin"], airport=row["airport"],
                                hub=row.get("hub"), departure_local=row["departure_local"],
                                landing_local=row["landing_local"], fares=prices))
        if options:
            shown += int(bool(row.get("hub")))
            if row["fare"] is None:
                row["display_fare"] = prices[0]
                if row.get("hub"):
                    row["connection_warning"] = CONNECTION_WARNING
    pricing.update(displayed_connections=shown, providers=sources, comparisons=comparisons)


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
    tasks = {task_key(t["provider"], t["id"]): t["criteria"] for t in search.tasks(search.reports()[0])
             if "unsupported" not in t}
    partial = {task_key(g["provider"], g["id"]) for g in coverage["gaps"] if g["status"] == "partial"}
    valid = set(coverage["completed"]) | partial
    unique, checks, prices = {}, {}, {}
    withheld = 0
    hubs = search.shortlist()["hubs"]
    links = []
    for page in pages:
        key = page.key
        if key not in tasks or key not in valid or (key in coverage["empty"] and page.flight_offers):
            raise ValueError("Report the matching provider task and its actual result before attaching quotes")
        criteria = tasks[key]
        day, ap = criteria["departure_date"], criteria["arrival"]
        multi = "routes" in criteria
        if multi:
            validate_multicity(page, criteria)
        elif page.leg_dates and [str(d) for d in page.leg_dates] != [day]:
            raise ValueError("The provider departure date does not match this task")
        elif page.search_url:
            query = parse_qs(urlsplit(page.search_url).query)
            # Only interpret recognizable date, ranking and airport query values.
            # Other sellers may encode "to" as a city ID or "sort" as a number.
            if (any(x != day for x in query.get("depart", []) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", x))
                    or any(x != page.sort_by for x in query.get("sort", []) if x in ("BEST", "CHEAPEST", "FASTEST"))
                    or any(x[:3] != ap for x in query.get("to", []) if re.fullmatch(r"[A-Z]{3}(?:\.AIRPORT)?", x))):
                raise ValueError("Search link conflicts with the selected date, sort or airport")
        checks.setdefault(key, set()).add(page.sort_by)
        if page.search_url:
            links.append(dict(task=key, provider=page.source, sort_by=page.sort_by, url=page.search_url))
        for q in page.flight_offers:
            if ((not multi and criteria.get("non_stop_only") and q.stops) or (q.airport and q.airport != ap)
                    or (q.origin and (q.origin not in tt.airports() or not tt.matches(q.origin, search.origin)))):
                raise ValueError("Quote conflicts with the original route or nonstop filter")
            identity = (page.source, key if multi else day, ap, page.stop_scope, q.model_dump_json())
            if identity in unique:
                unique[identity]["occurrences"] += 1
                continue
            if multi:
                index = connection_match(q, criteria, schedules, search, page)
                if index is None:
                    continue
                grade = "multi_city" if page.stop_scope == "legs" else "through_search"
            else:
                grade, index = classify(q, day, ap, schedules)
            match = schedules[index] if index is not None else None
            # General provider searches cannot restrict the transfer city. Do not let a
            # price summary invent a new route or identify a hub by airline alone.
            if not multi and criteria.get("transfer_airport") and q.hub != criteria["transfer_airport"]:
                withheld += 1
                continue
            if q.stops and (q.stops != 1 or (q.hub and ap not in hubs.get(q.hub, ()))
                            or (not q.hub and not match)):
                withheld += 1
                continue
            row = dict(q.model_dump(mode="json", exclude_none=True), departure_date=day, destination=ap,
                       match=grade, occurrences=1, provider=page.source, task=key, search_url=page.search_url,
                       candidate=match.flights if match else None,
                       time_scenarios=timing(search, day, ap, q),
                       preferred_clock=search.landing_period in ("any", period(q.arrival_time)))
            target = search.arrival_date or (search.departure_date if search.arrival_deadline else None)
            scenario = next((s for s in row["time_scenarios"] if s["target"]), None)
            row["date_check"] = "Arrival date unconfirmed" if not q.arrival_date else str(q.arrival_date)
            if multi or (grade == "exact" and not match.hub) or direct_match(q, criteria, match, search):
                row.update(stops=int(bool(match.hub)), hub=match.hub, note=CONNECTION_WARNING if multi else None,
                           schedule=dict(origin=match.origin, hub=match.hub, airport=match.airport,
                                         flights=match.flights, departure_local=match.departure_local,
                                         hub_arrival_local=match.hub_arrival_local,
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
            elif index not in prices or prices[index][0].total_price.amount > q.total_price.amount:
                prices[index] = (q, page.source)
    offers = list(schedules)
    attached = 0
    for index, (q, provider) in prices.items():
        original = schedules[index]
        if original.fare is None or (original.fare_scope == "party_total" and original.fare > q.total_price.amount):
            attached += 1
            offers[index] = original.model_copy(update=dict(fare=q.total_price.amount, fare_scope="party_total",
                    provider=provider, minimum_connection_min=q.minimum_connection_min if original.hub else None))

    def priority(row):
        target = search.arrival_date or (search.departure_date if search.arrival_deadline else None)
        scenarios = row["time_scenarios"]
        plausible = not target or (row.get("arrival_date") == str(target) if row.get("arrival_date")
                    else any(x["target"] and x["elapsed_min"] <= 24 * 60 for x in scenarios))
        return (row["stops"] > 1, not plausible, not row["preferred_clock"], row["candidate"] is None, row["stops"],
                row["total_price"]["currency"], row["total_price"]["amount"])
    # Schedule-only tasks and fully specified offers need no quote page.
    missing = {k: ["BEST"] for k, seen in checks.items() if k not in coverage["empty"] and "BEST" not in seen}
    return offers, dict(quotes=sorted(unique.values(), key=priority), pages=len(pages), searches=links, withheld=withheld,
                        returned=sum(len(p.flight_offers) for p in pages), unique_summaries=len(unique),
                        missing_sorts=missing, matched_fares=attached,
                        note="Check flight numbers, dates and baggage before booking. Multi-city prices may cover separate tickets.")


def passenger_results(rows, pricing, coverage, currency, rank_by, search):
    """Final display requires both a sourced itinerary and a whole-journey seller fare."""
    if coverage and (coverage.get("pending") or coverage.get("pending_searches") or coverage.get("retry_searches")):
        return []
    final = []
    for r in rows:
        if (not r.get("verified") or r["status"] not in ("eligible", "review")
                or r.get("landing_preference_match") is False or not r.get("duration_min")
                or not r.get("origin") or not r.get("airport")
                or (r.get("hub") and not (r.get("matches_window") and r.get("hub_arrival_local")
                                          and r.get("hub_departure_local")))):
            continue
        numbers = r["flights"].split()
        if len(numbers) != 1 + int(bool(r.get("hub"))) or not all(
                re.fullmatch(r"[A-Z0-9]{2}[0-9]{1,4}[A-Z]?", n) for n in numbers):
            continue
        # The matcher already checks carrier, dates, airports, stops and unique local times.
        fares = []
        if len(r.get("schedule_sources", [])) == len(numbers):
            for q in (pricing or {}).get("quotes", []):
                if (not q.get("schedule") or not q.get("search_url")
                        or any(r.get(k) != v for k, v in q["schedule"].items())):
                    continue
                if q.get("arrival_date") and q["arrival_date"] != r["landing_local"][:10]:
                    continue
                if q.get("minimum_connection_min") and (r.get("connection_min") or 0) < q["minimum_connection_min"]:
                    continue
                fares.append(dict(**q["total_price"], provider=q["provider"], search_url=q["search_url"],
                                  airlines=q["airlines"], bags_included=q.get("bags_included"),
                                  through_ticket=q.get("through_ticket"), match=q["match"]))
        if (r.get("source_url") and r.get("provider") and r["provider"] != "published schedules"
                and r.get("fare_scope") == "party_total" and r.get("fare")
                and not r.get("schedule_sources")):
            fares.append(dict(amount=r["fare"], currency=currency, provider=r["provider"],
                              search_url=r["source_url"], match="itinerary"))
        fares = [f for f in fares if f["amount"] > 0 and f["currency"] == currency
                 and f["search_url"].startswith("https://")]
        if not fares:
            continue
        lowest = min(fares, key=lambda f: f["amount"])
        if search and search.max_fare and lowest["amount"] > search.max_fare * sum(search.passengers.model_dump().values()):
            continue
        final.append(dict(r, display_fare=lowest, seller_verified=True))
    if rank_by == "cost":
        final.sort(key=lambda r: (r["display_fare"]["amount"], r["duration_min"]))
    return final
