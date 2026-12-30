"""Offline regression cases for the three interactive journeys."""
import unittest
from unittest.mock import patch

from pydantic import ValidationError

import agent_connector as c
from air import alerts
from air.search import Attempt, FlightSearch
from ground import hotel


def offer(i=0, **overrides):
    data = dict(flights=f"EX{i}", origin="PVG", airport="LHR", terminal="T2",
                departure_local="2026-12-24 02:25", landing_local="2026-12-24 07:10", fare=400+i)
    return c.Schedule(**dict(data, **overrides))


class Planning(unittest.TestCase):
    def test_date_only_and_flexible(self):
        with patch.object(FlightSearch, "shortlist", return_value={"hubs": {}, "departure_date":"2026-12-24"}):
            result = c.find_flights("Shanghai", destination_city="London", airport="LHR",
                                    arrival_date="2026-12-24", flex_days=1, egate=True,
                                    landing_period="morning", max_fare=420)
        self.assertEqual(set(result["departure_dates"]), {f"2026-12-{n}" for n in range(22, 26)})
        self.assertTrue(all("egate" not in task for task in result["search_plan"].values()))
        self.assertTrue(result["search"]["egate"])
        self.assertFalse(result["search"]["arrival_deadline"])

    def test_thursday_morning_not_previous_day(self):
        search = FlightSearch(origin="Shanghai", airport="LHR", arrival_date="2026-12-24",
                              departure_date="2026-12-24", passengers={}, checked_bags=False,
                              providers=["Trip.com"], fare_direct=["2026-12-23/direct-LHR","2026-12-24/direct-LHR"], landing_period="morning", max_fare=420)
        offers = [offer(flights="CA847"), offer(1,departure_local="2026-12-23 02:25",
                  landing_local="2026-12-23 07:10"), offer(2,fare=300,landing_local="2026-12-24 13:00"),
                  offer(3,fare=500)]
        with patch.object(FlightSearch, "shortlist", return_value={"hubs": {}}):
            for task in search.tasks(["Trip.com"]):
                search.attempts.append(Attempt(id=task["id"], provider="Trip.com", status="results"))
            data = c.compare_itineraries(offers, search=search)
        self.assertEqual(data["recommended"], "CA847")
        self.assertEqual(data["summary"]["eligible"], 2)
        self.assertEqual(data["summary"]["excluded"], 2)
        self.assertIn("Wed 23 Dec", data["recommended_offer"]["midnight_reminder"])

    def test_top_five_and_queue_sort(self):
        offers = [offer(i, terminal=f"T{i}") for i in range(6)]
        def queue(airport, terminal, landing, lane):
            return dict(status="standard", wait_max=12-int(terminal[1]))
        with patch.object(alerts, "forecast", side_effect=queue) as mock:
            ranked = c.compare_itineraries(offers)
            self.assertEqual(mock.call_count, 5)
            self.assertTrue(all("border_alert" in r for r in ranked["results"][:5]))
            self.assertNotIn("border_alert", ranked["results"][-1])
            self.assertEqual(c.compare_itineraries(offers, rank_by="queue")["recommended"], "EX5")
            self.assertEqual(mock.call_count, 11)

    def test_threshold_and_missing_data(self):
        for waits, peak, status in [([60], False, "long"), ([40, 75], True, "possible_long"),
                                    ([5], True, "peak"), ([0], False, "standard")]:
            with patch.object(alerts, "_london", return_value=[(n, peak, "07:40", "T2") for n in waits]):
                q = alerts.forecast("LHR", "", "2026-12-24 07:10")
                self.assertEqual(q["status"], status)
                self.assertTrue(q["assumed"])
        with patch.object(alerts, "_london", return_value=[(59.95, False, "07:40", "T2")]):
            q = alerts.forecast("LHR", "T2", "2026-12-24 07:10")
            self.assertEqual(q["status"], "standard")
            self.assertLess(q["wait_max"], alerts.LONG_WAIT_MIN)
        self.assertEqual(alerts.forecast("HKG", "", "2026-12-24 07:10")["status"], "unavailable")
        with patch.object(alerts, "_london", side_effect=c.ac.QueueUnavailable("fixture")):
            result = c.compare_itineraries([offer()])
            self.assertEqual(result["recommended_offer"]["border_alert"]["status"], "unavailable")

    def test_real_profiles(self):
        q = alerts.forecast("LHR", "T2", "2026-12-24 07:10", True)
        self.assertEqual(q["lane"], "eGate")
        self.assertIn("07:40", q["border_local"])
        q = alerts.forecast("DXB", "", "2026-12-24 07:10")
        self.assertEqual(q["lane"], "Staffed desk")
        self.assertIn("+04:00", q["border_local"])


class Arrivals(unittest.TestCase):
    def setUp(self):
        self.route = dict(airport="LHR", terminal="T2", landing="2026-12-24 07:10",
                          flight_number="CA847", exit_walk_min=20, border_queue_min=15)
        self.transfer = hotel.RoadTransfer(minutes=35, upper_minutes=50, source="Route fixture")
        self.policy = hotel.Policy(property_name="Test Hotel", source="hotel", source_url="https://example.org",
                                   checkin_from="15:00", checkin_to="22:00")

    def check(self, start, end="", policy=None, **kwargs):
        return c.check_hotel_arrival("LHR", "Test Hotel", "car", arrival_local=start,
                                     latest_local=end, route_source="Route fixture",
                                     policy=policy or self.policy, **kwargs)

    def test_pickup_and_door(self):
        p = c.predict_pickup(**self.route, role="driver")
        self.assertEqual(p["role"], "driver")
        self.assertLess(p["exit_range"][0], p["be_there"])
        self.assertEqual(p["range_local"][0], p["be_there"])
        delayed = c.predict_pickup(**self.route, landing_delay_min=30)
        self.assertIn("07:40", delayed["landing_local"])
        plan = c.plan_trip(**self.route, destination="Test Hotel", transport="taxi", transfer=self.transfer)
        self.assertIsNone(plan["slack_min"])
        self.assertGreater(plan["destination_range"][0], p["be_there"])
        tight = c.plan_trip(**self.route, destination="Test Hotel", transport="taxi",
                            transfer=self.transfer, arrive_by="08:00")
        self.assertEqual(tight["verdict"], "Late")
        result = c.check_hotel_arrival("LHR", "Test Hotel", "taxi", pickup_range=p["range_local"],
                                       transfer=self.transfer, policy=self.policy)
        self.assertEqual(result["hotel_range"], plan["destination_range"])
        self.assertEqual(result["actions"], ["early", "storage"])

    def test_hotel_uses_transit_arrival(self):
        with patch.object(c.gp,"plan",return_value={"options":[{"arrive_date":"2026-12-24","arrive":"16:30"}]}):
            check = c.check_hotel_arrival("LHR", "Test Hotel", "public_transport", policy=self.policy,
                                          landing=self.route["landing"], terminal="T2")
        self.assertEqual(check["actions"], [])
        self.assertIn("16:30", check["hotel_range"][0])

    def test_policy_boundaries(self):
        d = "2026-12-24 "
        for a, b, status in [("14:00","14:30","early"), ("14:45","15:15","possible_early"),
                             ("15:00","20:00","normal"), ("21:40","22:10","possible_late"),
                             ("22:20","23:30","late")]:
            self.assertEqual(self.check(d+a,d+b)["status"], status)
        self.assertFalse(self.check(d+"17:15")["actions"])
        self.assertEqual(self.check(d+"23:40","2026-12-25 00:15")["status"], "confirm_night")
        overnight = self.policy.model_copy(update={"checkin_to":"02:00"})
        self.assertEqual(self.check("2026-12-25 01:00",policy=overnight,stay_date=d.strip())["status"],"normal")
        start_only = self.policy.model_copy(update={"checkin_to":""})
        self.assertFalse(self.check(d+"17:00",policy=start_only)["actions"])
        self.assertFalse(self.check(d+"21:00",policy=start_only)["actions"])

    def test_booking_property_extracts_checkin_only(self):
        details = hotel.BookingDetails(name="Test Hotel", url="https://www.booking.com/hotel/gb/test.html",
            checkin_checkout_times={"checkin_from":"15:00:00", "checkout_to":"11:00"})
        result = c.check_hotel_arrival("LHR", "Test Hotel", "car", booking_details=details,
                                       arrival_local="2026-12-24 17:00", route_source="Test")
        self.assertEqual(result["policy"]["checkin_from"], "15:00")
        self.assertEqual(result["policy"]["checkin_to"], "")
        self.assertEqual(result["policy"]["source_url"], details.url)
        self.assertEqual(result["actions"], [])

    def test_lookup_and_unverified_policy(self):
        request = c.check_hotel_arrival("LHR", "Test Hotel", "car")["hotel_lookup"]
        self.assertIn("Test Hotel London", request["official_query"])
        self.assertEqual(request["provider_tool"], "accommodations_details")
        result = c.check_hotel_arrival("LHR","Test Hotel","taxi",arrival_local="2026-12-24 20:00",
                                       route_source="Test",lookup_complete=True)
        self.assertIsNone(result["policy"])
        self.assertEqual(result["actions"], ["enquiry"])
        for url in ["", "javascript:void(0)", "https://example.org"]:
            with self.assertRaises(ValidationError):
                hotel.Policy(source="Booking.com", property_name="Test Hotel", source_url=url)
        with self.assertRaises(c.ToolError):
            self.check("2026-12-24 20:00",policy=self.policy.model_copy(update={"property_name":"Other Hotel"}))
