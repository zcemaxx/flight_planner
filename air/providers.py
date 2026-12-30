"""Optional server-side flight sources. Only operator-configured adapters can run."""
from copy import deepcopy
from typing import Literal, Protocol

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from air import timetable as tt
from air.search import Attempt, FlightSearch, Provider, task_key


class Schedule(BaseModel):
    """One through itinerary. All times use each airport's local date and clock."""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    flights: str = Field(min_length=1, max_length=120)
    airport: str
    terminal: str = ""
    departure_local: str
    landing_london: str = Field(validation_alias=AliasChoices("landing_local", "landing_london"))
    origin: str = ""
    fare: float | None = Field(default=None, ge=0)
    source_url: str | None = Field(default=None, pattern=r"^https://[^/\s?#@]+(?:[/?#][^\s]*)?$", max_length=2048)
    fare_scope: Literal["party_total", "per_person", "unknown"] = "unknown"
    provider: Provider | None = None
    hub: str | None = None
    hub_arrival_local: str | None = None
    hub_departure_local: str | None = None
    connection_min: int | None = Field(default=None, ge=0)
    minimum_connection_min: int | None = Field(default=None, ge=0)
    separate_tickets: bool = False


class Batch(BaseModel):
    """One provider response for a single query. Report truncation, never invent prices."""
    offers: list[Schedule] = Field(max_length=250)
    currency: str = Field(pattern="^[A-Z]{3}$")
    partial: bool = False


class Adapter(Protocol):
    def search(self, criteria: dict, *, currency: str) -> Batch:
        """Implement a bounded read-only call. Raise OSError on transport failure."""
        ...


# No live third-party account is configured. Never accept adapter URLs or keys from chat.
BACKENDS: dict[str, Adapter] = {}


def normalize(offer, provider, criteria):
    """Reject offers which cannot be attributed to this query."""
    origin, airport = offer.origin.upper(), offer.airport.upper()
    hub = offer.hub.upper() if offer.hub else None
    if (origin not in tt.airports() or not tt.matches(origin, criteria["origin"])
            or airport != criteria["arrival"] or offer.departure_local[:10] != criteria["departure_date"]
            or (criteria.get("non_stop_only") and hub and not criteria.get("routes"))
            or (criteria.get("routes") and (offer.hub_departure_local or "")[:10] != criteria["routes"][1]["flight_date"])
            or (criteria.get("transfer_airport") and hub != criteria["transfer_airport"])
            or (offer.provider and offer.provider != provider)):
        raise ValueError("Offer outside search scope")
    if bool(hub) != bool(offer.hub_arrival_local or offer.hub_departure_local):
        raise ValueError("Incomplete hub")
    times = [tt.local(offer.departure_local, origin)]
    if hub:
        if not offer.hub_arrival_local or not offer.hub_departure_local:
            raise ValueError("Incomplete transfer times")
        times.extend([tt.local(offer.hub_arrival_local, hub), tt.local(offer.hub_departure_local, hub)])
    times.append(tt.local(offer.landing_london, airport))
    if any(tt.minutes(a, b) <= 0 for a, b in zip(times, times[1:])):
        raise ValueError("Invalid sequence")
    return offer.model_copy(update=dict(origin=origin, airport=airport, hub=hub, provider=provider))


def query_backend(adapter, name, criteria, currency):
    try:
        batch = Batch.model_validate(adapter.search(deepcopy(criteria), currency=currency))
        if batch.currency != currency:
            raise ValueError("Unexpected currency")
        valid = []
        for offer in batch.offers:
            try:
                valid.append(normalize(offer, name, criteria))
            except (KeyError, ValueError):
                continue
        if batch.partial or len(valid) != len(batch.offers):
            return valid, "partial", "Incomplete response or invalid itinerary"
        return valid, "results" if valid else "empty", ""
    except OSError:
        return [], "failed", "Provider transport error"
    except (ValueError, KeyError):
        return [], "failed", "Invalid response or unexpected currency"


def collect(search: FlightSearch, tasks, adapters: dict[str, Adapter], currency="GBP", limit=24):
    """Run selected backends and return remaining host work, keeping the complete evidence log."""
    host, offers, used = {}, [], 0
    for task in tasks:
        name, query = task["provider"], task["id"]
        if "unsupported" in task or task.get("archived"):
            continue
        if name not in adapters:
            host[task_key(name, query)] = task.get("arguments", task)
            continue
        criteria = task["criteria"]
        # Keep retries for server-only sources on the server. Both calls count.
        for attempt in range(2):
            if len(search.attempts) >= 250:
                raise ValueError("Too many provider attempts. Split the search into smaller date ranges.")
            if used >= limit:
                status, detail = "unavailable", "Backend request limit reached. Query skipped."
            else:
                used += 1
                rows, status, detail = query_backend(adapters[name], name, criteria, currency)
                offers.extend(rows)
            search.attempts.append(Attempt(provider=name, id=query, status=status, detail=detail))
            if attempt or status != "failed" or not criteria.get("transfer_airport"):
                break
    return dict(search_plan=host, backend_offers=[o.model_dump(mode="json") for o in offers],
                backend_currency=currency, backend_requests=used)
