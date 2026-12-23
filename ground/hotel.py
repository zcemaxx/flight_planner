"""Source-backed transfers and property policies. ChatGPT runs provider lookups.

The public server never opens provider-supplied URLs or accepts booking credentials.
Clock fields are evidence from the provider, never traveller form fields.
"""
from datetime import date, datetime, timedelta, timezone
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from air import timetable as tt

Transport = Literal["public_transport", "car", "taxi"]


class RoadTransfer(BaseModel):
    """Airport pickup point to the actual address. Excludes the walk to pickup."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    minutes: int = Field(ge=1, le=1440)
    upper_minutes: int | None = Field(default=None, ge=1, le=1440)
    source: str = Field(min_length=1, max_length=300, description="Route source or passenger-supplied scenario")

    @model_validator(mode="after")
    def ordered(self):
        if self.upper_minutes is not None and self.upper_minutes < self.minutes:
            raise ValueError("Road time upper bound must not precede the lower bound")
        return self


def shift(stamp, minutes):
    return (stamp.astimezone(timezone.utc) + timedelta(minutes=minutes)).astimezone(stamp.tzinfo)


def stamps(times):
    return [t.isoformat(timespec="minutes") for t in times]


def road(pickup, transfer, airport):
    start, end = [tt.local(t, airport) for t in pickup]
    if tt.minutes(start, end) < 0:
        raise ValueError("Pickup range must be chronological")
    return [shift(start, transfer.minutes), shift(end, transfer.upper_minutes or transfer.minutes)]


class Policy(BaseModel):
    """Property-specific evidence only. Use the provider's local check-in hours."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    source: Literal["hotel", "Booking.com", "booking_confirmation", "travel_provider"]
    property_name: str = Field(min_length=1, max_length=200)
    source_url: str = Field(default="", max_length=2048)
    checkin_from: str = ""
    checkin_to: str = ""
    anytime: bool = False
    late_instructions: str = Field(default="", max_length=400)

    @field_validator("checkin_from", "checkin_to")
    @classmethod
    def clock(cls, value, info):
        if not value:
            return value
        if info.field_name == "checkin_to" and value in {"24:00", "24:00:00"}:
            return "00:00"
        for pattern in ("%H:%M", "%H:%M:%S"):
            try:
                return datetime.strptime(value, pattern).strftime("%H:%M")
            except ValueError:
                pass
        raise ValueError("Use hotel-local HH:MM")

    @model_validator(mode="after")
    def validate_source(self):
        if self.anytime and (self.checkin_from or self.checkin_to):
            raise ValueError("Use either explicit 24-hour check-in or published clock times")
        if self.source == "booking_confirmation" and not self.source_url:
            return self
        url = urlsplit(self.source_url)
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or any(ch.isspace() or ch == "\\" for ch in self.source_url)):
            raise ValueError("Use a public HTTPS policy reference without credentials")
        if self.source == "Booking.com" and not (url.hostname == "booking.com" or url.hostname.endswith(".booking.com")):
            raise ValueError("Use the Booking.com property link from the connector")
        return self


class BookingHours(BaseModel):
    # Checkout fields can occur beside these fields. They have no bearing on arrival.
    checkin_from: str | None = None
    checkin_to: str | None = None


class BookingDetails(BaseModel):
    """Only these public fields from one matched accommodations_details record are needed."""
    name: str = Field(min_length=1, max_length=200)
    url: str = Field(max_length=2048)
    checkin_checkout_times: BookingHours | None = None

    def policy(self):
        hours = self.checkin_checkout_times or BookingHours()
        return Policy(source="Booking.com", property_name=self.name, source_url=self.url,
                      checkin_from=hours.checkin_from or "", checkin_to=hours.checkin_to or "")


def lookup_request(name, city):
    return dict(property_name=name, city=city, provider_tool="accommodations_details",
                fields=["name", "checkin_checkout_times", "url"],
                official_query=f"{name} {city} official hotel check-in hours late arrivals",
                instructions="Match the exact property and city. Use booking terms already supplied or "
                "a known provider property ID. Otherwise search the official hotel website automatically. "
                "Never request check-in times, invent a cutoff, or treat 24h reception as 24h check-in. "
                "If unresolved pass no policy. No booking or availability search.")


def assess(name, arrival, policy, stay_date=None):
    """Compare the full dated hotel arrival window to the booked night's local hours."""
    start, end = arrival
    if tt.minutes(start, end) < 0:
        raise ValueError("Hotel arrival range must be chronological")
    night = date.fromisoformat(stay_date) if stay_date else None
    if policy and policy.property_name.casefold().strip() != name.strip().casefold():
        raise ValueError("Match the hotel name to the verified property before applying its policy")
    result = dict(hotel=name, hotel_range=stamps(arrival), timezone=str(start.tzinfo),
                  stay_date=stay_date, policy=policy.model_dump() if policy else None)

    def answer(status, text, actions):
        return dict(result, status=status, advice=text, actions=actions)

    if not policy:
        return answer("unknown", "Check-in hours could not be verified. Ask reception about this arrival window.",
                      ["enquiry"])
    if not night and (start.date() != end.date() or start.hour < 5):
        return answer("confirm_night", "Check the reserved night before relying on access around midnight.",
                      ["enquiry"])
    anchor = night or start.date()
    if policy.anytime and start.date() == end.date() == anchor:
        return answer("normal", "The property explicitly allows check-in at any time.", [])
    if not policy.checkin_from and not policy.checkin_to:
        return answer("unknown", "Check-in hours are unavailable.", ["enquiry"])
    if policy.checkin_from == policy.checkin_to:
        return answer("partial", "The published times are ambiguous. Confirm access with reception.", ["enquiry"])
    # Compare local wall clocks against the service date. An end after midnight
    # belongs to the next calendar day, not to the morning of the booked day.
    def local(value):
        return datetime.fromisoformat(f"{anchor}T{value}") if value else None
    opening, closing = local(policy.checkin_from), local(policy.checkin_to)
    if closing and ((opening and closing <= opening) or (not opening and closing.hour < 5)):
        closing += timedelta(days=1)
    lo, hi = start.replace(tzinfo=None), end.replace(tzinfo=None)
    if opening and closing and lo < opening and hi >= closing:
        return answer("partial", "Your arrival range spans both limits. Confirm access with reception.", ["enquiry"])
    if closing and hi >= closing:
        return answer("late" if lo >= closing else "possible_late",
                      "Check-in may be closed. Ask reception how to collect your key and hold your room.", ["late"])
    if opening and lo < opening:
        return answer("early" if hi < opening else "possible_early",
                      "You may arrive before check-in. Ask about early access or luggage storage.", ["early", "storage"])
    if not opening or not closing:
        if opening and not closing and start.date() == end.date() == anchor:
            return answer("start_only", "You’re due after check-in opens. No closing time was published.", [])
        return answer("partial", "Only part of the check-in policy is published. Confirm access if needed.",
                      ["enquiry"])
    return answer("normal", "Your arrival window fits the hotel’s check-in hours. No need to contact reception.", [])
