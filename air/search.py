"""Stateless flight and stay search plans. The host executes provider tools."""
from datetime import date, timedelta
from functools import lru_cache
from typing import Annotated, ClassVar, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from air import history, hubs as international, registry, timetable as tt

TRIP = "Trip.com"
PUBLISHED = "published schedules"
BOOKING = "Booking.com"
Mode = Literal["flights_only", "airport_arrival", "door_to_door"]
LandingPeriod = Literal["any", "morning", "afternoon", "evening"]
LONDON_AIRPORTS = {"LHR": "Heathrow", "LGW": "Gatwick", "STN": "Stansted", "LTN": "Luton",
                   "LCY": "London City", "SEN": "Southend"}
LONDON_ARRIVALS = frozenset({"LHR", "LGW"}).intersection(registry.ENABLED)
SUPPORTED_ARRIVALS = LONDON_ARRIVALS.union(international.HUBS)

# City names in the IATA data can include namesakes and small airfields.
# Only London has ground routes and a border queue model.
CITY_AIRPORTS = {
    "paris": ("CDG", "ORY"), "new york": ("JFK", "EWR", "LGA"),
    "tokyo": ("HND", "NRT"), "shanghai": ("PVG", "SHA"), "beijing": ("PEK", "PKX"),
    "sydney": ("SYD",), "madrid": ("MAD",), "rome": ("FCO", "CIA"),
}


def london(city):
    return tt.plain(city) in {"london", "lon", "london, uk"}


def london_code(value):
    """Recognise display-only airports too, without enabling them in the registry."""
    name = tt.plain(value).removesuffix(" airport")
    for code, label in LONDON_AIRPORTS.items():
        if name in {code.lower(), label.lower(), "london " + label.lower()}:
            return code
    return ""


@lru_cache(maxsize=256)
def _city_codes(city):
    if hub := international.code_for(city):
        return (hub,)
    if city in CITY_AIRPORTS:
        return CITY_AIRPORTS[city]
    if city.upper() in tt.airports() and len(city) == 3:
        return (city.upper(),)
    return tuple(sorted(k for k, v in tt.airports().items() if tt.plain(v["city"]) == city))


def arrival_airports(city, airport=""):
    if london(city):
        if not LONDON_ARRIVALS:
            raise registry.Uncovered()
        if airport:
            code = registry.resolve(airport)
            if code not in LONDON_ARRIVALS:
                raise registry.Uncovered()
            return (code,)
        return tuple(sorted(LONDON_ARRIVALS))
    codes = _city_codes(tt.plain(city)) if city.strip() else ()
    if airport:
        if airport.upper() not in codes:
            raise ValueError("Choose an arrival airport in the destination city")
        return (airport.upper(),)
    if not codes or len(codes) > 4 or len({tt.airports()[c]["tz"] for c in codes}) != 1:
        raise ValueError("Specify a destination airport IATA code to identify this city")
    return codes


def provider_name(value):
    name = " ".join(value.split())
    if not name or ":" in name:
        raise ValueError("Use a provider name without a colon")
    aliases = {"trip": TRIP, "trip.com": TRIP, "booking": BOOKING, "booking.com": BOOKING,
               "expedia": "Expedia", "expedia.com": "Expedia"}
    return aliases.get(name.casefold(), name.casefold())


Provider = Annotated[str, Field(max_length=60), AfterValidator(provider_name)]


def task_key(provider, task):
    # Keep the original single-provider Trip.com keys valid for existing clients.
    return task if provider == TRIP else f"{provider}:{task}"


class Party(BaseModel):
    model_config = ConfigDict(extra="forbid")
    adults: int = Field(default=1, ge=1)
    children: int = Field(default=0, ge=0)
    infants: int = Field(default=0, ge=0)


class Attempt(BaseModel):
    """One reported outcome. Use '*' with unavailable for an inaccessible plugin."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    id: str = Field(min_length=1, max_length=80)
    provider: Provider | None = None
    status: Literal["results", "empty", "failed", "partial", "unsupported", "unavailable"]
    detail: str = Field(default="", max_length=240)


class SearchLog(BaseModel):
    default_source: ClassVar[str] = TRIP
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    providers: list[Provider] = Field(default_factory=list, max_length=12)
    attempts: list[Attempt] = Field(default_factory=list, max_length=250)

    def reports(self):
        providers = dict.fromkeys(self.providers)
        reports = []
        for attempt in self.attempts:
            prefix, _, task = attempt.id.rpartition(":")
            provider = attempt.provider
            if prefix:
                if provider and provider_name(prefix) != provider:
                    raise ValueError("Search ID and provider disagree")
                provider = provider_name(prefix)
            if not provider:
                if len(self.providers) > 1:
                    raise ValueError("Name the provider on each cross-provider attempt")
                provider = self.providers[0] if self.providers else self.default_source
            if task == "*" and attempt.status != "unavailable":
                raise ValueError("Only unavailable can apply to a whole plugin")
            providers[provider] = None
            reports.append((provider, task, attempt))
        if len(providers) > 12:
            raise ValueError("Use up to 12 providers per search")
        return list(providers) or [self.default_source], reports


class HotelSearch(SearchLog):
    """One requested stay. Start a new log when the dates, party or destination change."""
    destination: str = Field(min_length=1, max_length=150)
    check_in: date
    check_out: date
    rooms: int = Field(default=1, ge=1)
    adults: int = Field(default=1, ge=1)
    children_ages: list[Annotated[int, Field(ge=0, le=17)]] = Field(default_factory=list)
    hotel_name: str | None = None

    @model_validator(mode="after")
    def valid_dates(self):
        if self.check_out <= self.check_in:
            raise ValueError("Check-out must be after check-in")
        return self

    def tasks(self, providers):
        stay = self.model_dump(mode="json", exclude={"providers", "attempts"}, exclude_none=True)
        for provider in providers:
            tool = {TRIP: "search_hotels", BOOKING: "accommodations_search_v2"}.get(provider)
            yield dict(kind="hotel", provider=provider, id="hotel", tool=tool, criteria=stay)


class BookingRoute(BaseModel):
    """One dated airport pair of legs, shared by all matching flight combinations."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    origin: str = Field(pattern="^[A-Z]{3}$")
    hub: str = Field(pattern="^[A-Z]{3}$")
    airport: str = Field(pattern="^[A-Z]{3}$")
    departure: date
    onward: date

    def criteria(self, search, hubs):
        if (self.origin not in tt.airports() or not tt.matches(self.origin, search.origin)
                or self.airport not in arrival_airports(search.destination_city, search.airport)
                or self.airport not in hubs.get(self.hub, ())
                or self.departure not in search.dates() or self.onward < self.departure):
            raise ValueError("Booking.com connection outside the dated search")

        def sector(a, b, day):
            return dict(departure=dict(iata_code=a, iata_type="AIRPORT"),
                        arrival=dict(iata_code=b, iata_type="AIRPORT"), flight_date=day.isoformat())

        return dict(origin=self.origin, transfer_airport=self.hub, arrival=self.airport,
                    departure_date=self.departure.isoformat(), non_stop_only=True,
                    routes=[sector(self.origin, self.hub, self.departure),
                            sector(self.hub, self.airport, self.onward)],
                    passengers=search.passengers.model_dump(), checked_bags=search.checked_bags)


class FlightSearch(SearchLog):
    """Copy from find_flights. Append an attempt per actual search, latest retry wins."""
    default_source = PUBLISHED
    origin: str = Field(min_length=1)
    destination_city: str = Field(default="London", min_length=1, max_length=100)
    mode: Mode | None = None
    departure_date: date
    # Set only for a flexible departure. The first day is the destination deadline
    # date, the second is the previous calendar date, both searched at origin.
    arrival_deadline: str = ""
    arrival_date: date | None = None
    flex_days: int = Field(default=0, ge=0, le=1)
    landing_period: LandingPeriod = "any"
    max_fare: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    passengers: Party
    checked_bags: bool
    egate: bool | None = None  # Local pickup preference, excluded from provider requests.
    airport: str = ""
    via: list[str] | None = None
    long_layover: bool = False
    booking_routes: list[BookingRoute] = Field(default_factory=list, max_length=250)
    booking_direct: list[str] = Field(default_factory=list, max_length=32)

    def target_booking(self, candidates):
        """Use local departure dates, including the day after an overnight transfer."""
        routes, direct = {}, {}
        for item in candidates:
            if not item["preferred"]:
                continue
            day = item["departure_local"][:10]
            if item["hub"]:
                routes[BookingRoute(origin=item["origin"], hub=item["hub"], airport=item["airport"],
                                    departure=day, onward=item["hub_departure_local"][:10])] = None
            elif not self.long_layover:
                direct[self.query_id(day, "direct", item["airport"])] = None
        self.booking_routes = list(routes)
        self.booking_direct = list(direct)

    @model_validator(mode="after")
    def valid_window(self):
        codes = arrival_airports(self.destination_city, self.airport)
        if self.arrival_date and (self.arrival_deadline or self.arrival_date != self.departure_date):
            raise ValueError("Use one destination date as the search anchor")
        if self.arrival_deadline and self.flex_days:
            raise ValueError("Flexible dates require a date-only search")
        if not london(self.destination_city) and self.mode == "door_to_door":
            raise ValueError("Local public transport is Coming soon. Choose flights_only or airport_arrival.")
        if self.arrival_deadline:
            deadline = tt.local(self.arrival_deadline, codes[0])
            if deadline.date() != self.departure_date:
                raise ValueError("Keep the original deadline date for a flexible search")
        return self

    def dates(self):
        offsets = [0]
        if self.arrival_deadline or self.arrival_date or self.flex_days:
            offsets.append(-1)
        if self.flex_days:
            offsets.append(1)
            if self.arrival_date:
                offsets.append(-2)
        return tuple(self.departure_date + timedelta(days=n) for n in offsets)

    def query_id(self, day, category, airport):
        key = f"{category}-{airport}"
        return f"{day}/{key}" if len(self.dates()) > 1 else key

    def shortlist(self):
        arrivals = arrival_airports(self.destination_city, self.airport)
        if not SUPPORTED_ARRIVALS.issuperset(arrivals):
            raise registry.Uncovered()
        # A via preference can narrow the recorded network, never expand it.
        return history.shortlist(self.origin, self.departure_date, arrivals[0] if len(arrivals) == 1 else "",
                                 self.via, self.long_layover)

    def plan(self, hubs, provider=None):
        # Each transfer is a filter on a through journey. Never synthesize a
        # connection by pricing two independent tickets.
        # A broad London query can return unsupported airports. Combining LHR
        # and LGW in one query can fill every result slot with the first one.
        arrivals = arrival_airports(self.destination_city, self.airport)
        if not SUPPORTED_ARRIVALS.issuperset(arrivals):
            raise registry.Uncovered()

        def request(day, airport, transfers=None, hub=None):
            if provider != TRIP:
                criteria = dict(origin=self.origin, arrival=airport, departure_date=day.isoformat(),
                                passengers=self.passengers.model_dump(), checked_bags=self.checked_bags)
                if transfers == 0:
                    criteria["non_stop_only"] = True
                if hub:
                    criteria.update(transfer_airport=hub, transfers=1)
                return criteria
            segment = dict(departLocations=[{"name": self.origin}], arriveLocations=[{"name": airport}],
                           departDate=day.strftime("%Y%m%d"))
            args = dict(tripType="oneWay", locale="en-US", segments=[segment],
                        passengers=self.passengers.model_dump())
            filters = {}
            if self.checked_bags:
                filters["hasCheckedBaggage"] = True
            if hub:
                filters["transferCities"] = [tt.airports()[hub]["city"] or hub]
            if filters:
                args["filters"] = filters
            if transfers is not None:
                args["preferences"] = {"transferCount": {"filter": {"values": [transfers]}}}
            return args

        requests = {}
        for day in self.dates():
            for ap in arrivals:
                if not self.long_layover:
                    requests[self.query_id(day, "direct", ap)] = request(day, ap, 0)
                requests[self.query_id(day, "general", ap)] = request(day, ap)
        for day in reversed(self.dates()):
            for hub, airports in hubs.items():
                for ap in airports:
                    if ap in arrivals:
                        requests[self.query_id(day, hub, ap)] = request(day, ap, 1, hub)
        return requests

    def tasks(self, providers, hubs=None):
        hubs = self.shortlist()["hubs"] if hubs is None else hubs
        for provider in providers:
            requests = self.plan(hubs, provider)
            if provider == BOOKING and self.booking_routes:
                for route in dict.fromkeys(self.booking_routes):
                    key = f"{route.departure}/{route.hub}-{route.airport}-{route.origin}-{route.onward}"
                    yield dict(kind="flight", provider=provider, id=key, tool="flights_search",
                               sorts=["BEST", "CHEAPEST", "FASTEST"], criteria=route.criteria(self, hubs))
                requests = {key: args for key, args in requests.items()
                            if key in self.booking_direct and args.get("non_stop_only")}
            if provider == TRIP:
                generic = self.plan(hubs)
            for key, args in requests.items():
                task = dict(kind="flight", provider=provider, id=key)
                if provider == TRIP:
                    yield dict(task, tool="search_flights", arguments=args, criteria=generic[key])
                    continue
                criteria = args
                if provider == PUBLISHED:
                    via = criteria.get("transfer_airport")
                    allowed = sorted(code for code, destinations in hubs.items()
                                     if criteria["arrival"] in destinations)
                    criteria["allowed_hubs"] = allowed
                    if via:
                        route = f"via {via}"
                    elif criteria.get("non_stop_only") or not allowed:
                        route = "nonstop"
                    else:
                        route = ("via " if self.long_layover else "nonstop or via ") + ", ".join(allowed) + " only"
                    query = (f"{self.origin} to {criteria['arrival']} {route} "
                             f"{criteria['departure_date']} official airline timetable")
                    yield dict(task, tool="web_search", query=query, criteria=criteria)
                    continue
                if provider == BOOKING and "transfer_airport" in criteria:
                    task["unsupported"] = "Provide dated legs to target a Booking.com multi-city search"
                yield dict(task, tool="flights_search" if provider == BOOKING else None, criteria=criteria)

    def coverage(self):
        return search_coverage(self)


def search_coverage(*logs):
    """Rebuild each provider's plan from the original criteria and reported calls."""
    tasks, latest, failures = {}, {}, {}
    for log in logs:
        providers, reports = log.reports()
        scoped = {task_key(t["provider"], t["id"]): t for t in log.tasks(providers)}
        tasks.update(scoped)
        for provider, task, attempt in reports:
            key = task_key(provider, task)
            if task == "*":
                # Losing access partway through should preserve successful calls.
                for k, t in scoped.items():
                    if t["provider"] == provider:
                        latest.setdefault(k, attempt)
            elif key not in scoped:
                raise ValueError("Unknown search ID for this provider and search type")
            elif "unsupported" in scoped[key] and attempt.status in ("results", "empty"):
                raise ValueError(scoped[key]["unsupported"])
            else:
                latest[key] = attempt
                if attempt.status == "failed":
                    failures[key] = failures.get(key, 0) + 1

    pending, completed, empty, gaps = [], [], [], []
    for key, task in tasks.items():
        attempt = latest.get(key)
        if not attempt and "unsupported" not in task:
            pending.append(key)
        elif attempt and attempt.status in ("results", "empty"):
            completed.append(key)
            if attempt.status == "empty":
                empty.append(key)
        else:
            gaps.append(dict(kind=task["kind"], provider=task["provider"], id=task["id"],
                             status=attempt.status if attempt else "unsupported",
                             detail=attempt.detail if attempt else task["unsupported"]))
    kinds = {t["kind"] for t in tasks.values()}
    usable = {tasks[k]["kind"] for k in completed} | {g["kind"] for g in gaps if g["status"] == "partial"}
    ready = not pending and usable == kinds
    if pending:
        action = ("Run each pending_searches item with its named provider, then recheck. "
                  "Use host web search for published schedules. Otherwise use arguments or map criteria to the installed tool's schema. "
                  "A null tool means select the matching native search tool. "
                  "Report unsupported filters or unavailable plugins as gaps. Never book.")
    elif not ready:
        action = "No usable " + " or ".join(sorted(kinds - usable)) + " searches. Disclose gaps."
    elif gaps:
        action = "Disclose provider gaps. Compare available results as partial coverage only."
    else:
        action = "Compare returned results. Completed searches do not prove full inventory."
    # Server retries already appear in the log. Offer exactly one host retry for
    # a failed targeted hub query, never for a successful empty response.
    retries = [t for key, t in tasks.items()
               if t["kind"] == "flight" and "unsupported" not in t
               and t["id"].split("/")[-1].split("-")[0] not in ("direct", "general")
               and failures.get(key) == 1 and latest[key].status == "failed"]
    if retries:
        action = "Run retry_searches once per failed hub and recheck. " + (action if pending else "Keep all prior results.")
    first = tasks[pending[0]] if pending else (retries[0] if retries else {})
    return dict(completed=completed, empty=empty, gaps=gaps, pending=pending,
                pending_searches=[tasks[key] for key in pending],
                retry_searches=retries,
                complete=not pending and not gaps, ready_to_compare=ready,
                next_request=first.get("arguments", first.get("criteria")), action=action)
