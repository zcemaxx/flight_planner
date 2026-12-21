"""Stateless search instructions for the host's Trip.com plugin. No provider calls."""
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from air import history, registry, timetable as tt


class Party(BaseModel):
    model_config = ConfigDict(extra="forbid")
    adults: int = Field(default=1, ge=1)
    children: int = Field(default=0, ge=0)
    infants: int = Field(default=0, ge=0)


class Attempt(BaseModel):
    """One actual connector call. Use partial for skipped routes or incomplete results."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    id: str = Field(min_length=1, max_length=16)
    status: Literal["results", "empty", "failed", "partial"]
    detail: str = Field(default="", max_length=240)


class FlightSearch(BaseModel):
    """Copy from find_flights. Append an attempt per actual search, latest retry wins."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    origin: str = Field(min_length=1)
    departure_date: date
    passengers: Party
    checked_bags: bool
    airport: str = ""
    via: list[str] | None = None
    long_layover: bool = False
    attempts: list[Attempt] = Field(default_factory=list, max_length=100)

    def shortlist(self):
        airport = registry.resolve(self.airport) if self.airport else ""
        return history.shortlist(self.origin, self.departure_date, airport, self.via, self.long_layover)

    def plan(self, hubs):
        # Each transfer is a filter on a through journey. Never synthesize a
        # connection by pricing two independent tickets.
        # A broad London query can return unsupported airports. Combining LHR
        # and LGW in one query can fill every result slot with the first one.
        arrivals = [registry.resolve(self.airport)] if self.airport else sorted(registry.ENABLED)

        def request(airport, transfers=None, hub=None):
            segment = dict(departLocations=[{"name": self.origin}], arriveLocations=[{"name": airport}],
                           departDate=self.departure_date.strftime("%Y%m%d"))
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

        requests = {f"general-{ap}": request(ap) for ap in arrivals}
        if not self.long_layover:
            requests.update({f"direct-{ap}": request(ap, 0) for ap in arrivals})
        for hub, airports in hubs.items():
            for ap in airports:
                requests[f"{hub}-{ap}"] = request(ap, 1, hub)
        return requests

    def coverage(self):
        # Recompute the full plan, independent of the displayed flight count.
        requests = self.plan(self.shortlist()["hubs"])
        latest = {a.id: a for a in self.attempts}
        if latest.keys() - requests.keys():
            raise ValueError("Unknown search ID. Use the current find_flights search_plan keys.")
        pending = [key for key in requests if key not in latest]
        completed = [key for key, a in latest.items() if a.status in ("results", "empty")]
        gaps = [a.model_dump() for a in latest.values() if a.status in ("failed", "partial")]
        ready = not pending and any(a.status != "failed" for a in latest.values())
        if pending:
            action = "Run each pending Trip.com search_flights request separately, then recheck coverage."
        elif not ready:
            action = "Every search failed. Report the failures. Do not infer availability."
        elif gaps:
            action = "Disclose gaps. Compare available offers as partial results only."
        else:
            action = "Compare all returned offers. Completed searches do not prove full inventory."
        return dict(completed=completed, empty=[k for k, a in latest.items() if a.status == "empty"],
                    gaps=gaps, pending=pending, complete=not pending and not gaps, ready_to_compare=ready,
                    next_request=requests[pending[0]] if pending else None, action=action)
