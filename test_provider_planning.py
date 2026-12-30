"""Offline checks for host, backend and historical search paths."""
import os
import unittest
from unittest.mock import patch

from starlette.testclient import TestClient

import agent_connector as c
from air import history
from air.search import Attempt
from air.providers import Batch, collect


def flight(code="EX42", landing="07:10", price=450):
    return c.Schedule(flights=code, origin="PEK", airport="LHR", terminal="T3",
                      departure_local="2027-03-25 02:00", landing_local="2027-03-25 " + landing, fare=price)


def dated_legs():
    def sector(number, origin, dest, dep, arr):
        return c.tt.Leg(flight=number, origin=origin, destination=dest, terminal="T3" if dest == "LHR" else "",
                        departure_local="2027-03-25 "+dep, arrival_local="2027-03-25 "+arr,
                        source="https://example.org/schedule")
    return [sector("EX42", "PEK", "LHR", "02:00", "07:10"),
            sector("EX43", "PEK", "DOH", "01:00", "06:10"),
            sector("EX44", "DOH", "LHR", "08:00", "12:10")]


class Fixture:
    def __init__(self, price):
        self.price = price
        self.calls = []

    def search(self, criteria, *, currency):
        self.calls.append(criteria)
        if criteria.get("transfer_airport"):
            return Batch(currency=currency, offers=[])
        if self.price is None:
            raise TimeoutError("private diagnostic")
        return Batch(currency=currency, offers=[flight(price=self.price)])


class ProviderTests(unittest.TestCase):
    def test_beijing_dubai_fallback(self):
        for providers in (["Booking.com"], ["Trip.com"], []):
            a = c.find_flights("Beijing", date="2027-03-25", destination_city="Dubai", providers=providers)
            self.assertEqual(len(a["planning_leads"]), 5)
            self.assertIn("DOH", a["hubs"])
            self.assertTrue(any(x["hub"] for x in a["planning_leads"]))
            self.assertTrue(any(x["observations"][0].get("arrival_weekdays") for x in a["planning_leads"]))
            log = a["search"]
            log["attempts"] = [dict(id="*", status="unavailable")]
            result = c.compare_itineraries([], search=c.FlightSearch(**log))
            self.assertIsNone(result["recommended_offer"])
            self.assertEqual(result["planning_leads"], a["planning_leads"])
            self.assertFalse(result["coverage"]["ready_to_compare"])

    def test_hub_clock_weekday_wrap(self):
        first = dict(typical_arrival_local="23:40", arrival_weekdays=["Sun"])
        second = dict(typical_departure_local="01:30", departure_weekdays=["Mon"])
        self.assertEqual(history.transfer_pattern([first, second], False)[0]["typical_gap_min"], 110)
        second["departure_weekdays"] = ["Sun"]
        self.assertEqual(history.transfer_pattern([first, second], False), [])
        self.assertIsNone(history.transfer_pattern([first, {}], False))
        second["typical_departure_local"] = "unknown"
        self.assertIsNone(history.transfer_pattern([first, second], False))

    def test_no_price_lookups_before_shortlisting(self):
        backend = Fixture(425)
        with patch.dict(c.BACKENDS, {"one": backend}, clear=True):
            for legs in (None, [], dated_legs()[1:2], dated_legs()[:1]):
                result = c.find_flights("Beijing", date="2027-03-25", airport="LHR",
                                        providers=["one", "Booking.com"], route_legs=legs,
                                        landing_period="evening")
                self.assertFalse(result["pricing_ready"])
                self.assertEqual(result["shortlisted_count"], 0)
                self.assertNotIn("price_next", result["discovery"])
                self.assertEqual(result["backend_requests"], 0)
                self.assertTrue(result["search_plan"])
                self.assertTrue(all(t["provider"] == c.PUBLISHED for t in result["search_plan"].values()))
                log = c.FlightSearch(**result["search"])
                self.assertTrue(all(t["provider"] == c.PUBLISHED for t in log.coverage()["pending_searches"]))
                log.attempts.append(Attempt(id="DOH-LHR", provider="Booking.com", status="failed"))
                with self.assertRaises(ValueError):
                    log.coverage()
            self.assertEqual(backend.calls, [])

    def test_same_hub_at_two_airports_and_missing_sectors(self):
        backend = Fixture(425)
        with patch.dict(c.BACKENDS, {"one": backend}, clear=True):
            args = dict(origin="Beijing", date="2027-03-25", destination_city="London", via=["DOH"])
            for legs in (dated_legs()[:2], dated_legs()[::2]):
                result = c.find_flights(**args, route_legs=legs)
                self.assertIn("DOH-LHR", result["pending_routes"])
                self.assertFalse(result["pricing_ready"])
            result = c.find_flights(**args, route_legs=dated_legs())
            self.assertEqual(set(result["pending_routes"]), {"direct-LGW", "DOH-LGW"})
            self.assertEqual(backend.calls, [])
            for key in ["DOH-LHR", "general-LGW", "IST-LGW"]:
                with self.assertRaises(c.ToolError):
                    c.find_flights(**args, route_legs=dated_legs(), route_outcomes={key: "empty"})
            self.assertEqual(backend.calls, [])
            result = c.find_flights(**args, route_legs=dated_legs(),
                                    route_outcomes={"direct-LGW": "empty", "DOH-LGW": "failed"})
            self.assertTrue(result["pricing_ready"])
            self.assertTrue(backend.calls)
            self.assertEqual(result["search"]["route_status"]["DOH-LGW"], "failed")

    def test_merge_servers_and_preserve_privacy(self):
        a, b = Fixture(400), Fixture(360)
        with patch.dict(c.BACKENDS, {"one": a, "two": b}, clear=True):
            plan = c.find_flights("Beijing", date="2027-03-25", airport="LHR", via=["DOH"], egate=True, route_legs=dated_legs())
        self.assertNotIn("egate", str(a.calls))
        self.assertFalse(plan["search_plan"])
        self.assertEqual(plan["backend_requests"], len(a.calls) + len(b.calls))
        self.assertEqual(len(plan["backend_offers"]), 2)
        result = c.compare_itineraries([c.Schedule(**row) for row in plan["backend_offers"]],
                                       search=c.FlightSearch(**plan["search"]))
        self.assertEqual(result["summary"]["duplicates_removed"], 1)
        self.assertEqual(result["recommended_offer"]["provider"], "two")
        self.assertTrue(result["planning_leads"])

    def test_mixed_host_and_server_preserves_explicit_choice(self):
        a = Fixture(None)
        with patch.dict(c.BACKENDS, {"one": a}, clear=True):
            plan = c.find_flights("Beijing", date="2027-03-25", airport="LHR",
                                  providers=["one", "Booking.com"], via=["DOH"], route_legs=dated_legs())
            self.assertTrue(all(key.startswith("Booking.com:") for key in plan["search_plan"]))
            self.assertNotIn("private diagnostic", str(plan))
            self.assertTrue(any(x["status"] == "failed" for x in plan["search"]["attempts"]))
            self.assertTrue(plan["planning_leads"])
            omitted = c.find_flights("Beijing", date="2027-03-25", airport="LHR", providers=["Trip.com"])
            self.assertEqual(omitted["backend_requests"], 0)

    def test_backend_hub_retries_stay_on_server(self):
        a = Fixture(None)
        with patch.object(a, "search", side_effect=TimeoutError("redact me")), patch.dict(
                c.BACKENDS, {"example": a}, clear=True):
            plan = c.find_flights("Beijing", date="2027-03-25", airport="LHR", via=["DOH"], route_legs=dated_legs())
        self.assertEqual(plan["backend_requests"], 3)  # nonstop and two hub attempts
        self.assertNotIn("redact me", str(plan))
        self.assertFalse(c.FlightSearch(**plan["search"]).coverage()["retry_searches"])

    def test_limit_and_invalid_rows(self):
        search = c.FlightSearch(**c.find_flights("Beijing", date="2027-03-25",
                                                airport="LHR", providers=["one"], via=["DOH"], route_legs=dated_legs())["search"])
        a = Fixture(100)
        with patch.object(a, "search", return_value=Batch(currency="GBP", offers=[
                flight(), flight().model_copy(update={"origin": "PVG"})])):
            result = collect(search, search.tasks(search.providers), {"one": a}, limit=1)
        self.assertEqual(len(result["backend_offers"]), 1)
        self.assertEqual(search.attempts[0].status, "partial")
        self.assertEqual(search.attempts[1].status, "unavailable")
        self.assertEqual(result["backend_requests"], 1)

    def test_door_ranking_uses_actual_destination_margin(self):
        def journey(ap, terminal, land, destination, goal, *args, **kw):
            # The later touchdown avoids a long queue and reaches the hotel first.
            earlier = land.hour == 7
            return dict(options=[dict(arrive_date="2027-03-25", arrive="09:35" if earlier else "09:05",
                                      slack_min=25 if earlier else 55, meets_buffer=True)],
                        airside=[], destination_matched="Example", alternative_places=[], verdict="ok")
        with patch.object(c.gp, "plan", side_effect=journey):
            offers = [flight("EX10", "07:10", 300), flight("EX20", "08:00", 330)]
            result = c.compare_itineraries(offers, "Example", "2027-03-25 10:00", rank_by="door_arrival")
            self.assertEqual(result["recommended"], "EX20")
            self.assertEqual(result["recommended_offer"]["arrive"], "09:05")
            self.assertEqual(c.compare_itineraries(offers, "Example", "2027-03-25 10:00",
                                                   rank_by="cost")["recommended"], "EX10")
        with self.assertRaises(c.ToolError):
            c.compare_itineraries(offers, rank_by="door_arrival")

    def test_aggregate_counter(self):
        with patch.dict(os.environ, TRIPLANNER_SITE_COUNTS="1"), patch.object(c.usage, "record") as record:
            with TestClient(c.http_app(), base_url="http://localhost:8000") as client:
                headers = {"Origin": "https://zcemaxx.github.io"}
                path = "/site/count/door"
                self.assertEqual(client.post(path, headers=headers).status_code, 204)
                self.assertEqual(client.post(path).status_code, 400)
                self.assertEqual(client.post(path+"?name=no", headers=headers).status_code, 400)
                self.assertEqual(client.post(path+"x", headers=headers).status_code, 400)
                record.assert_called_once_with("site:door")
