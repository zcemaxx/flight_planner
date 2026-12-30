"""Offline acceptance tests, using synthetic dated offers, FR24 and TfL responses."""
import json
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from starlette.testclient import TestClient
import requests
import agent_connector as c
from air import history, live
import usage


def timetable_tasks(found):
    """Index discovery queries by their unqualified id for single-source reports."""
    assert found["stage"] == "discovery"
    assert all(t["provider"] == c.PUBLISHED for t in found["search_plan"].values())
    return {t["id"]: t for t in found["search_plan"].values()}


def london_legs():
    def dated(number, start, end, depart, arrive):
        return dict(flight=number, origin=start, destination=end, terminal="T2" if end == "LHR" else "",
                    departure_local="2026-12-23 "+depart,
                    arrival_local="2026-12-23 "+arrive, source="https://example.org/airline")
    return [dated("CA937", "PEK", "LHR", "14:30", "17:50"),
            dated("EK307", "PEK", "DXB", "00:40", "05:30"),
            dated("EK001", "DXB", "LHR", "07:45", "11:40")]


def ride(line="elizabeth", start="2026-12-24T08:30", end="2026-12-24T09:20"):
    return dict(arrivalDateTime=end, duration=50, legs=[
        dict(departureTime=start, duration=50, mode={"id": "national-rail"},
             instruction={"summary": line}, arrivalPoint={"commonName": "London Bridge"},
             routeOptions=[dict(name=line, lineIdentifier={"id": line})])])


def report(ids, **kwargs):
    return [dict(name=i, id=i, lineStatuses=[{"statusSeverityDescription":
            "Suspended" if i == "gatwick-express" else "Good Service"}]) for i in ids]


class Trips(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(c.gp, "station_origin", return_value="test"))
        self.journey = self.enterContext(patch.object(c.tfl, "journey", return_value={"journeys": [ride()]}))
        self.status = self.enterContext(patch.object(c.tfl, "line_status", side_effect=report))

    def test_family_connector_and_missing(self):
        found = c.find_flights("Shanghai", "2026-12-23")["flights"]
        self.assertGreaterEqual(len(found), 5)
        offers = []
        for i, item in enumerate(found[:5]):
            hub = item["hub"]
            extra = {}
            if hub:
                extra = dict(hub=hub, hub_arrival_local="2026-12-23 20:00",
                             hub_departure_local="2026-12-23 22:00", minimum_connection_min=70)
            offers.append(c.Schedule(flights=item["flights"], airport=item["airport"], terminal=item["terminal"],
                origin=item["origin"], departure_local=f"2026-12-23 {14+i:02}:00",
                landing_london="2026-12-24 04:40", fare=2000-100*i, fare_scope="party_total", **extra))
        for criterion in ("cost", "duration", "connections", "deadline"):
            result = c.compare_itineraries(offers, "hotel", "2026-12-24 11:00", checked_bags=True, egate=False,
                party_size=4, departure_date="2026-12-23", rank_by=criterion,
                shortlist=[r["flights"] for r in found[:6]])
            self.assertEqual(len(result["results"]), 5)
            self.assertTrue(all(r["verified"] and r["fare"] > 0 and r["duration_min"] > 0
                                and r["border_queue_min"] >= 0 for r in result["results"]))
            self.assertEqual(result["missing"], [dict(flights=found[5]["flights"], status="not in supplied offers")])
            self.assertEqual(result["recommended"], found[3 if criterion == "connections" else 4]["flights"])
            if criterion == "cost":
                self.assertTrue(result["results"][0]["shortest"])
                self.assertTrue(result["results"][0]["cheapest"])
        bad = c.compare_itineraries(offers, "hotel", departure_date="2026-12-24",
                                    shortlist=[found[0]["flights"]])
        self.assertFalse(bad["results"])
        self.assertIsNone(bad["recommended"])
        self.assertEqual(len(bad["missing"]), 1)

    def test_beijing_thursday(self):
        found = c.find_flights("Beijing", "2026-12-23", airport="LHR")["flights"]
        self.assertTrue(any(i["terminal"] == "T2" for i in found))
        p = c.plan_trip("LHR", "T2", "2026-12-24 05:45", "London Bridge", "10:00",
                        border_queue_min=20)
        self.assertEqual(p["latest_landing_date"], "2026-12-24")
        self.assertEqual(p["latest_landing"], "07:42")
        self.assertEqual(p["options"][0]["get_off_at"], "London Bridge")
        self.assertEqual(p["options"][0]["slack_min"], 40)

    def test_unsupported_every_tool(self):
        for fn, args in [
            (c.check_passport, dict(airport="MAN")),
            (c.flight_info, dict(airport="MAN", date="2026-12-24", flight_number="BA298")),
            (c.find_flights, dict(airport="Manchester", origin="PVG", date="2026-12-23")),
            (c.compare_itineraries, dict(destination="hotel", itineraries=[c.Schedule(
                flights="ZZ1", airport="MAN", terminal="T1", departure_local="x", landing_london="y", fare=2)])),
            (c.plan_trip, dict(airport="MAN", terminal="T1", landing="", destination="")),
            (c.predict_pickup, dict(airport="MAN", terminal="T1", landing="")),
            (c.line_status, dict(airport="MAN"))]:
            result = fn(**args)
            self.assertEqual(result["reason"], "not covered yet")
            coverage = {"LGW", "LHR"}
            if fn in (c.find_flights, c.flight_info, c.predict_pickup):
                coverage.update({"DXB", "DOH", "AUH", "HKG", "SIN"})
            self.assertEqual(set(result["covered_airports"]), coverage)
        self.journey.assert_not_called()
        self.status.assert_not_called()

    def test_airport_exit_and_landing_deadlines_without_ground_transport(self):
        arrival = c.Schedule(origin="PVG", airport="LGW", terminal="N", flights="EX1",
                             departure_local="2026-12-24 02:25", landing_local="2026-12-24 07:10", fare=400)
        args = dict(itineraries=[arrival], destination="  ", arrive_by="2026-12-24 08:00", checked_bags=True)
        with patch.object(c.gp, "border_queue", return_value=(15, "staffed desks", "model")) as queue:
            landing = c.compare_itineraries(**args)
            queue.assert_not_called()
            self.assertEqual(landing["mode"], "flights_only")
            self.assertEqual(landing["recommended_offer"]["slack_min"], 35)
            self.assertIsNone(landing["passport_assumption"])
            self.assertIn("Wed 23 Dec", landing["recommended_offer"]["midnight_reminder"])
            self.assertNotIn("route", landing["results"][0])
            exit_plan = c.compare_itineraries(**args, mode="airport_arrival", exit_walk_min=12)
            row, = exit_plan["results"]
            self.assertEqual(row["status"], "excluded")
            self.assertGreater(row["exit_local"], "2026-12-24T08:00")
            self.assertEqual(row["border_queue_min"], 15)
            self.assertEqual(row["airside"][-1]["minutes"], 12)
            self.assertNotIn("station", str(row["airside"]))
            self.assertNotIn("route", row)
            queue.assert_called_once()
        with self.assertRaises(c.ToolError):
            c.compare_itineraries(**args, mode="door_to_door")
        self.journey.assert_not_called()

    def test_other_cities_keep_local_time_but_have_no_demo_recommendations(self):
        with patch.object(c.history, "shortlist", side_effect=AssertionError), patch.object(
                c.gp, "airside", side_effect=AssertionError):
            form = c.show_traveller_form(destination_city="Paris", egate=True, arrive_by="2026-03-29 01:30")
            self.assertEqual(form["mode"], "flights_only")
            self.assertIsNone(form["egate"])
            self.assertEqual(c.show_traveller_form(airport="ORY")["destination_city"], "Paris")
            found = c.find_flights("Shanghai", destination_city="Paris", arrive_by="2026-12-24 09:00",
                                   via=["HKG"], mode="flights_only")
            self.assertEqual(found["reason"], "not covered yet")
            self.assertNotIn("search_plan", found)
            offer = c.Schedule(origin="PVG", airport="CDG", flights="EX1", fare=400,
                               departure_local="2026-12-24 02:00", landing_local="2026-12-24 08:00+01:00")
            result = c.compare_itineraries([offer], destination_city="Paris", arrive_by="2026-12-24 09:00")
            self.assertIsNone(result["recommended_offer"])
            self.assertIsNone(result["recommended"])
            self.assertEqual(result["results"][0]["status"], "excluded")
            self.assertEqual(result["results"][0]["duration_min"], 13*60)
            self.assertEqual(result["results"][0]["arrival_timezone"], "Europe/Paris")
            self.assertNotIn("landing_london", result["results"][0])
            ny = c.find_flights("Paris", date="2026-12-24", destination_city="New York", airport="EWR")
            self.assertEqual(ny["reason"], "not covered yet")
            self.assertNotIn("search_plan", ny)
            with self.assertRaises(c.ToolError):
                c.compare_itineraries([offer], destination_city="Paris", mode="airport_arrival")
            with self.assertRaises(c.ToolError):
                c.find_flights("Paris", date="2026-12-24", destination_city="New York", airport="LHR")
        self.journey.assert_not_called()

    def test_coming_soon_arrivals_cannot_be_selected_for_shopping(self):
        expected = {"LHR", "LGW"}
        for code in ("STN", "LTN", "LCY", "SEN"):
            with self.subTest(airport=code):
                prefill = c.show_traveller_form(airport=code, arrive_by="2026-12-24 10:00")
                self.assertEqual(prefill["destination_city"], "London")
                self.assertEqual(prefill["airport"], code)
                self.assertEqual(set(prefill["supported_airports"]), expected)
                found = c.find_flights("Shanghai", date="2026-12-24", airport=code)
                self.assertEqual(found["reason"], "not covered yet")
                self.assertNotIn("search_plan", found)
        for code in ("LHR", "LGW", ""):
            found = c.find_flights("Shanghai", date="2026-12-24", airport=code)
            selected = {code} if code else expected
            self.assertEqual({k.split("-")[-1] for k in found["search_plan"]}, selected)
            self.assertTrue(all(r["airport"] in selected for r in found["flights"]))
        self.journey.assert_not_called()

    def test_coming_soon_arrivals_cannot_win_or_hide_a_supported_flight(self):
        def flight(code, fare):
            return c.Schedule(flights="EX"+code, origin="PVG", airport=code, terminal="T2",
                              departure_local="2026-12-24 02:00", landing_local="2026-12-24 07:00", fare=fare)
        blocked = ["STN", "LTN", "LCY", "SEN"]
        unsupported = [flight(code, 1) for code in blocked]
        empty = c.compare_itineraries(unsupported)
        self.assertIsNone(empty["recommended"])
        self.assertIsNone(empty["recommended_offer"])
        self.assertFalse(empty["results"])
        for code in ("LHR", "LGW"):
            result = c.compare_itineraries(unsupported + [flight(code, 1000)])
            self.assertEqual(result["recommended_offer"]["airport"], code)
            self.assertEqual([r["airport"] for r in result["results"]], [code])
            self.assertEqual(set(result["skipped_airports"]), set(blocked))
        found = c.find_flights("Shanghai", date="2026-12-23", airport="LGW", via=["DXB"], providers=["Trip.com"])
        record = found["search"]
        record["attempts"] = [dict(id=k, status="results" if k == "DXB-LGW" else "empty")
                              for k in timetable_tasks(found)]
        dubai = c.Schedule(source_url="https://example.org/schedule", flights="EX10 EX11", origin="PVG", airport="LGW", fare=800,
                           departure_local="2026-12-23 18:00", landing_local="2026-12-24 07:00",
                           hub="DXB", hub_arrival_local="2026-12-23 23:00",
                           hub_departure_local="2026-12-24 00:30", minimum_connection_min=60)
        result = c.compare_itineraries(unsupported + [dubai], search=c.FlightSearch(**record))
        self.assertEqual(result["recommended_offer"]["airport"], "LGW")
        self.assertEqual(result["hub_outcomes"]["DXB"]["best"]["flights"], "EX10 EX11")
        self.journey.assert_not_called()

    def test_add_address_without_rescheduling_or_losing_hubs(self):
        found = c.find_flights("Shanghai", date="2026-12-23", mode="flights_only", via=["DOH"], airport="LHR", providers=["Trip.com"])
        self.assertIn("DOH-LHR", timetable_tasks(found))
        record = found["search"]
        record["attempts"] = [dict(id=k, status="results" if k == "DOH-LHR" else "empty")
                              for k in timetable_tasks(found)]
        flight = c.Schedule(source_url="https://example.org/schedule", origin="PVG", airport="LHR", terminal="T2", flights="EX1 EX2", fare=700,
                            hub="DOH", minimum_connection_min=50, departure_local="2026-12-23 12:00",
                            hub_arrival_local="2026-12-23 19:20", hub_departure_local="2026-12-23 21:00",
                            landing_local="2026-12-24 05:00")
        args = dict(search=c.FlightSearch(**record), itineraries=[flight], arrive_by="2026-12-24 11:00")
        initial = c.compare_itineraries(**args)
        self.journey.assert_not_called()
        self.assertEqual(initial["mode"], "flights_only")
        later = c.compare_itineraries(**args, destination="London Bridge")
        self.assertEqual(later["mode"], "door_to_door")
        self.assertEqual(later["coverage"], initial["coverage"])
        self.assertEqual(later["hub_outcomes"]["DOH"]["best"]["arrive"], "09:20")
        self.journey.assert_called()

    def test_withheld_and_midnight(self):
        result = c.predict_pickup("LGW", "North", "2026-12-23 23:55", checked_bags=True, exit_walk_min=10,
                                  assistance=True, assistance_min=10)
        self.assertIn("Standard staffed", result["passport_assumption"])
        self.assertTrue(result["pickup_london"].startswith("2026-12-24"))
        self.assertLess(result["be_there"], result["pickup_london"])
        self.assertIn("staffed desks", str(result["steps"]))
        self.assertTrue(c.check_passport(egate=True)["egate_eligible"])
        self.assertFalse(c.check_passport("UK", egate=False)["egate_eligible"])

    def test_gatwick_disruption(self):
        self.journey.return_value = {"journeys": [ride("gatwick-express", end="2026-12-24T09:14"),
                                                  ride("thameslink")]}
        bad = c.line_status(["Gatwick Express"], airport="LGW")
        self.assertEqual(bad["avoid_lines"], ["gatwick-express"])
        p = c.plan_trip("LGW", "South", "2026-12-24 05:20", "London Bridge", "10:00")
        self.assertEqual([opt["legs"][0]["line"] for opt in p["options"]], ["thameslink"])
        self.assertIn("gatwick-express", p["avoided_lines"])

    def test_historic_only_and_seasons(self):
        with patch.object(live, "lookup", side_effect=AssertionError("Unexpected live lookup")):
            found = c.find_flights("Shanghai", "2027-04-01")
        self.assertIn("historically operated, not verified", found["status"])
        self.assertTrue(any(item["hub"] for item in found["flights"]))
        self.assertTrue(all("fare" not in f for f in found["flights"]))
        self.assertIn("different IATA season", found["flights"][0]["legs"][0]["flags"])
        self.assertEqual(history.season(date(2026, 10, 24)), "S26")
        self.assertEqual(history.season(date(2026, 10, 25)), "W26")
        stale = history.shortlist("PVG", date(2027, 1, 30), today=date(2027, 1, 30))
        self.assertIn("last seen more than 28 days ago", stale["flights"][0]["legs"][0]["flags"])
        self.journey.assert_not_called()

    def test_beijing_hubs_and_uncertain_observations(self):
        day = date(2026, 12, 23)
        limited = history.shortlist("Beijing", day, limit=1)
        self.assertTrue(limited["truncated"])
        self.assertEqual(set(limited["hubs"]), {"AUH", "DOH", "DXB", "HKG", "SIN"})
        self.assertEqual(limited["hubs"]["DXB"], ["LGW", "LHR"])
        found = history.shortlist("Beijing", day)
        legs = {f["legs"][0]["flight"]: f["legs"][0] for f in found["flights"] if f["hub"] == "DXB"}
        for number in ("EK307", "EK309"):
            self.assertIsNone(legs[number]["last_seen"])
            self.assertIn("uncertain last observation date", legs[number]["flags"])
            self.assertEqual(legs[number]["last_seen_to"], "2026-12-18")
        self.assertEqual(legs["EK307"]["last_seen_from"], "2026-12-15")
        self.assertEqual(legs["EK309"]["last_seen_from"], "2026-12-16")
        self.assertTrue(all(item["status"] == history.LABEL for item in found["flights"]))

    def test_legacy_history_merge_and_new_exact_observation(self):
        week = ["2026-12-11", "2026-12-17"]
        zone = ZoneInfo("Asia/Dubai")
        exact = date(2026, 12, 16)
        self.assertEqual(history.last_seen_window({"days_seen": "Tue Wed"}, week, zone), (exact, exact))
        self.assertIsNone(history.last_seen_window({"days_seen": ""}, week, zone))
        self.assertEqual(history.last_seen_window({"last_seen": "2026-12-16"}, week, zone), (exact, exact))
        folder = Path(self.enterContext(TemporaryDirectory()))
        path = folder / "history.csv"
        path.write_text("flight,origin,destination,terminal,timezone,typical_arrival_local,last_seen\n"
                        "EK307,PEK,DXB,T3,Asia/Dubai,05:26,2026-12-05\n", encoding="utf-8")
        leg = next(row for row in history.snapshot() if row["flight"] == "EK307")
        with patch.object(history, "snapshot", return_value=[leg]):
            history.write_snapshot(folder)
        saved, = history.rows(path)
        self.assertEqual(saved["last_seen"], "")
        self.assertEqual(saved["last_seen_to"], "2026-12-18")
        newer = dict(leg, last_seen="2026-12-22", last_seen_from="2026-12-22", last_seen_to="2026-12-22")
        with patch.object(history, "snapshot", return_value=[newer]):
            history.write_snapshot(folder)
        self.assertEqual(next(history.rows(path))["last_seen"], "2026-12-22")

    def test_planning_without_a_flight_plugin(self):
        plan = c.find_flights("Shanghai", arrival_date="2027-02-25", destination_city="Dubai",
                              checked_bags=True, landing_period="afternoon", via=["DOH"])
        self.assertNotIn("Trip.com", json.dumps(plan))
        self.assertEqual(plan["search"]["providers"], ["published schedules"])
        for day in ("2027-02-24", "2027-02-25"):
            task = plan["search_plan"][f"published schedules:{day}/DOH-DXB"]
            self.assertEqual(task["tool"], "web_search")
            self.assertIn(day, task["query"])
            self.assertIn("DOH", task["query"])
            self.assertTrue(task["criteria"]["checked_bags"])
        self.assertTrue(plan["planning_leads"])
        for lead in plan["planning_leads"]:
            self.assertIn("not verified", lead["status"])
            self.assertIn("hypothetical_border_alert", lead)
        log = c.FlightSearch(**plan["search"])
        self.assertEqual(set(log.coverage()["pending"]), set(plan["search_plan"]))
        plan["search"]["attempts"] = [dict(id="*", status="unavailable")]
        coverage = c.FlightSearch(**plan["search"]).coverage()
        self.assertFalse(coverage["ready_to_compare"])
        self.assertTrue(coverage["gaps"])

    def test_public_timetable_without_a_price(self):
        plan = c.find_flights("Shanghai", date="2027-02-25", airport="LHR", mode="flights_only")
        log = plan["search"]
        log["attempts"] = [dict(id=k, status="results" if k.endswith(":direct-LHR") else "empty")
                           for k in plan["search_plan"]]
        search = c.FlightSearch(**log)
        row = c.Schedule(origin="PVG", flights="EX101", airport="LHR", terminal="T2",
                         departure_local="2027-02-25 01:00", landing_local="2027-02-25 07:00")
        with self.assertRaisesRegex(c.ToolError, "source_url"):
            c.compare_itineraries([row], search=search)
        row.source_url = "https://airline.example/timetable"
        result = c.compare_itineraries([row], search=search)
        self.assertIsNone(result["recommended_offer"])
        self.assertFalse(result["results"][0]["cheapest"])
        self.assertIn("border_alert", result["results"][0])
        self.assertIsNone(result["results"][0]["fare"])
        timed = c.compare_itineraries([row], search=search, rank_by="duration")
        self.assertEqual(timed["recommended_offer"]["source_url"], row.source_url)
        priced = row.model_copy(update={"fare": 300})
        mixed = c.compare_itineraries([row, priced], search=search)
        self.assertEqual(mixed["recommended_offer"]["fare"], 300)
        search.max_fare = 400
        self.assertEqual(c.compare_itineraries([row], search=search)["results"][0]["status"], "review")

    def test_search_scope_and_failed_calls(self):
        result = c.find_flights("Beijing", "2026-12-23", airport="LGW", via=["Dubai"], long_layover=True, providers=["Trip.com"])
        self.assertEqual(set(timetable_tasks(result)), {"general-LGW", "DXB-LGW"})
        dubai = timetable_tasks(result)["DXB-LGW"]
        self.assertEqual(dubai["criteria"]["arrival"], "LGW")
        self.assertEqual(dubai["criteria"]["transfer_airport"], "DXB")
        record = result["search"]
        record["attempts"] = [dict(id=k, status="failed", detail="timeout") for k in timetable_tasks(result)]
        check = c.check_search_coverage(c.FlightSearch(**record))
        self.assertFalse(check["complete"])
        self.assertFalse(check["ready_to_compare"])
        self.assertEqual(len(check["gaps"]), 2)
        record["attempts"].append(dict(id="general-LGW", status="empty"))
        check = c.check_search_coverage(c.FlightSearch(**record))
        self.assertEqual(check["empty"], ["published schedules:general-LGW"])
        self.assertEqual([gap["id"] for gap in check["gaps"]], ["DXB-LGW"])
        self.assertFalse(check["complete"])
        record["attempts"].append(dict(id="unknown", status="results"))
        with self.assertRaises(c.ToolError):
            c.check_search_coverage(c.FlightSearch(**record))
        self.journey.assert_not_called()

    def test_spring_clock_and_repeat(self):
        summer = c.predict_pickup("LHR", "T5", "2026-03-29 00:55", exit_walk_min=5, border_queue_min=0)
        self.assertEqual(summer["pickup_london"], "2026-03-29T02:30+01:00")
        autumn = c.predict_pickup("LHR", "T5", "2026-10-25 01:55+01:00", exit_walk_min=5, border_queue_min=0)
        self.assertEqual(autumn["pickup_london"], "2026-10-25T01:30+00:00")
        before = datetime(2026, 3, 29, 0, 55)
        self.assertEqual(c.gp.shift(before, 10).hour, 2)

    def test_refresh_public_guard(self):
        with patch.dict(os.environ, {"PRIVATE_REPOSITORY": "false"}), self.assertRaises(SystemExit):
            c.refresh.receive()


class Transport(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, dict(TESTER_TOKENS="alpha,beta", USAGE_DB=folder+"/counts.sqlite3",
            PER_TOKEN_DAILY_CAP="1", FR24_DAILY_CAP="2", FR24_MODE="production", FR24_API_TOKEN="fixture",
            OPENSKY_LICENSED="false")))
        self.client = self.enterContext(TestClient(c.http_app(), base_url="http://localhost:8000"))
        self.enterContext(patch.object(live, "_cache", {}))
        self.request = self.enterContext(patch.object(requests, "get"))
        self.day = datetime.now(timezone.utc).date().isoformat()
        self.args = dict(airport="LHR", flight_number="BA298", confirmed=True, date=self.day)

    def call(self, tool, args, token=None):
        headers = {"Accept": "application/json, text/event-stream"}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        r = self.client.post("/mcp", headers=headers, json=dict(jsonrpc="2.0", id=1,
             method="tools/call", params=dict(name=tool, arguments=args)))
        self.assertEqual(r.status_code, 200)
        return r.json()["result"]["structuredContent"]

    def test_beijing_dubai_shortlist_precedes_all_fare_requests(self):
        args = dict(origin="Beijing", destination_city="Dubai", arrival_date="2027-03-31",
                    landing_period="afternoon", mode="flights_only")
        self.call("show_traveller_form", args)
        first = self.call("find_flights", args)
        sources = ["example fares", "Booking.com"]
        early = self.call("find_flights", dict(args, providers=sources))
        self.assertEqual(first["search_plan"], early["search_plan"])
        self.assertFalse(first["pricing_ready"])
        self.assertEqual(first["stage"], "discovery")
        self.assertEqual(set(first["discovery"]["allowed_hubs"]), {"SIN", "DOH", "HKG"})
        log = first["search"]
        log["attempts"] = [dict(id=k, status="failed") for k in first["search_plan"]]
        coverage = self.call("check_search_coverage", dict(search=log))
        self.assertFalse(coverage["pricing_ready"])
        self.assertTrue(coverage["retry_searches"])
        self.assertTrue(all(t["provider"] == c.PUBLISHED for t in coverage["retry_searches"]))

        def leg(number, start, end, dep, arr):
            return dict(flight=number, origin=start, destination=end, departure_local="2027-03-31 "+dep,
                        arrival_local="2027-03-31 "+arr, source="https://example.org/schedule")
        legs = [leg("EX10", "PEK", "DXB", "07:25", "11:50"),
                leg("EX11", "PEK", "SIN", "00:05", "06:25"),
                leg("EX12", "PEK", "SIN", "00:25", "06:50"),
                leg("EX13", "SIN", "DXB", "10:35", "13:45"),
                leg("EX14", "PKX", "DOH", "01:45", "06:05"),
                leg("EX15", "DOH", "DXB", "09:55", "12:10")]
        partial = self.call("find_flights", dict(args, route_legs=legs[:3], providers=sources))
        self.assertEqual(partial["stage"], "unpriced")
        self.assertFalse(partial["pricing_ready"])
        self.assertTrue(all(t["provider"] == c.PUBLISHED for t in partial["search_plan"].values()))
        self.assertIn("2027-03-31/SIN-DXB", partial["pending_routes"])
        direct = self.call("find_flights", dict(args, landing_period="any", route_legs=legs[:1], providers=sources))
        self.assertEqual(direct["shortlisted_count"], 1)
        self.assertFalse(direct["pricing_ready"])
        self.assertEqual(direct["backend_requests"], 0)
        remaining = self.call("find_flights", dict(args, route_legs=legs, providers=sources))
        self.assertFalse(remaining["pricing_ready"])
        self.assertIn("2027-03-31/HKG-DXB", remaining["pending_routes"])
        self.assertNotIn("2027-03-31/SIN-DXB", remaining["pending_routes"])
        outcomes = {key: "empty" for key in remaining["pending_routes"]}
        outcomes["2027-03-31/HKG-DXB"] = "unavailable"
        priced = self.call("find_flights", dict(args, route_legs=legs, providers=sources, route_outcomes=outcomes))
        self.assertFalse(priced["pending_routes"])
        self.assertEqual(priced["search"]["route_status"]["2027-03-31/HKG-DXB"], "unavailable")
        self.assertTrue(priced["pricing_ready"])
        self.assertEqual(priced["stage"], "pricing")
        self.assertEqual(priced["shortlisted_count"], 3)
        self.assertEqual(len(priced["search_plan"]), 4)
        self.assertEqual({(t["provider"], t["criteria"]["transfer_airport"])
                          for t in priced["search_plan"].values()},
                         {(p,h) for p in sources for h in ("DOH", "SIN")})
        self.request.assert_not_called()

    def test_flexible_partial_results_and_legacy_schema(self):
        args = dict(origin="Beijing", destination_city="Dubai", date="2027-03-31",
                    flex_days=1, checked_bags=True, mode="flights_only", landing_period="afternoon",
                    passengers={"adults": 2})
        def leg(number, start, end, dep, arr):
            return dict(flight=number, origin=start, destination=end, departure_local="2027-03-31 "+dep,
                        arrival_local="2027-03-31 "+arr, source="https://example.org/schedule")
        legs = [leg("EX10", "PEK", "DXB", "07:25", "11:50"),
                leg("EX11", "PEK", "SIN", "00:05", "06:25"),
                leg("EX13", "SIN", "DXB", "10:35", "13:45")]
        first = self.call("find_flights", args)
        self.assertEqual(len(first["pending_routes"]), 12)
        partial = self.call("find_flights", dict(args, route_legs=legs))
        legacy = self.call("find_flights", dict(args, scheduled_legs=legs))
        self.assertEqual(legacy["discovery"], partial["discovery"])
        self.assertFalse(partial["pricing_ready"])
        self.assertEqual(len(partial["pending_routes"]), 10)
        result = self.call("compare_itineraries", dict(itineraries=[], search=partial["search"], route_legs=legs))
        self.assertTrue(result["checked_bags"])
        self.assertEqual(result["party_size"], 2)
        self.assertEqual({r.get("hub") or "" for r in result["results"]}, {"", "SIN"})
        self.assertIn("DOH", result["hub_outcomes"])
        self.request.assert_not_called()

    def test_health_auth_and_date_question(self):
        self.assertEqual(self.client.get("/health").text, "ok")
        self.assertEqual(self.client.post("/internal/refresh").status_code, 403)
        with patch.dict(os.environ, {"OPENSKY_LICENSED": "true", "REFRESH_TOKEN": "separate"}):
            for headers in ({}, {"Authorization": "Bearer alpha"}):
                self.assertEqual(self.client.post("/internal/refresh", headers=headers).status_code, 401)
        self.assertEqual(self.call("flight_info", {"flight_number": "BA298"})["source"], "input")
        self.assertEqual(self.call("flight_info", dict(self.args, confirmed=False))["source"], "input")
        self.request.assert_not_called()

    def test_international_shopping_and_chauffeur_pickup(self):
        examples = [("DXB", "Dubai", "T3", "+04:00"), ("AUH", "Abu Dhabi", "A", "+04:00"),
                    ("DOH", "Doha", "Main", "+03:00"), ("HKG", "Hong Kong", "T1", "+08:00"),
                    ("SIN", "Singapore", "T4", "+08:00")]
        with patch.object(c.gp, "airside", side_effect=AssertionError("UK airside")), patch.object(
                c.gp, "plan", side_effect=AssertionError("TfL")), patch.object(
                c.ac, "egate_check", side_effect=AssertionError("UK passport model")):
            for code, city, terminal, offset in examples:
                with self.subTest(code=code):
                    criteria = dict(origin="Shanghai", destination_city=city, mode="airport_arrival",
                                    arrive_by="2026-12-25 02:00", checked_bags=True)
                    form = self.call("show_traveller_form", dict(criteria, egate=True))
                    self.assertEqual(form["supported_airports"], [code])
                    self.assertEqual(form["mode"], "airport_arrival")
                    modelled = code in ("DXB", "AUH", "DOH")
                    self.assertIs(form["egate"], True if modelled else None)
                    self.assertEqual(form["public_transport"], "Coming soon")
                    transfer = "HKG" if code == "DOH" else "DOH"
                    found = self.call("find_flights", dict(criteria, providers=["Trip.com"], via=[transfer]))
                    self.assertEqual(found["arrival_airports"], [code])
                    self.assertTrue(any(f["airport"] == code and not f["hub"] for f in found["flights"]))
                    self.assertNotIn("LHR", found["arrival_airports"])
                    self.assertEqual(len(found["departure_dates"]), 2)
                    for key, args in timetable_tasks(found).items():
                        self.assertEqual(args["criteria"]["arrival"], code)
                        self.assertTrue(key.endswith("-"+code))
                    record = found["search"]
                    self.assertIn("2026-12-24/"+transfer+"-"+code, timetable_tasks(found))
                    hits = {"2026-12-24/direct-"+code, "2026-12-24/"+transfer+"-"+code}
                    record["attempts"] = [dict(id=k, status="results" if k in hits else "empty")
                                          for k in timetable_tasks(found)]
                    self.assertTrue(self.call("check_search_coverage", {"search":record})["complete"])
                    direct = dict(source_url="https://example.org/schedule", airport=code, origin="PVG", terminal=terminal, flights="EX12", fare=150,
                                  departure_local="2026-12-24 10:00", landing_local="2026-12-24 23:30")
                    via = dict(direct, hub=transfer, hub_arrival_local="2026-12-24 14:00", fare=250,
                               hub_departure_local="2026-12-24 16:00", minimum_connection_min=65,
                               flights="EX13 EX14")
                    compared = self.call("compare_itineraries", dict(search=record, checked_bags=True,
                                         itineraries=[direct,via], passport="GB", exit_walk_min=12))
                    self.assertEqual(compared["recommended_offer"]["airport"], code)
                    self.assertEqual(compared["hub_outcomes"][transfer]["eligible"], 1)
                    self.assertEqual(compared["public_transport"], "Coming soon")
                    self.assertIsNone(compared["passport_assumption"])
                    row = compared["results"][0]
                    if modelled:
                        q = row["immigration"]
                        self.assertEqual(q["channel"], "staffed")
                        self.assertTrue(q["channel_assumed"])
                        border = "00:25" if code == "DXB" else "00:20"
                        self.assertEqual(q["border_local"], "2026-12-25T"+border+offset)
                        clear = datetime.fromisoformat(q["border_local"]) + timedelta(minutes=q["clearance_min"])
                        bags = datetime.fromisoformat("2026-12-25T00:30"+offset)
                        pickup = max(clear + timedelta(minutes=5), bags) + timedelta(minutes=12)
                        self.assertEqual(row["pickup_local"], pickup.isoformat(timespec="minutes"))
                    else:
                        self.assertEqual(row["immigration"]["status"], "provisional")
                        expected_clock = {"HKG":"00:57", "SIN":"00:52"}
                        self.assertEqual(row["pickup_local"], "2026-12-25T"+expected_clock[code]+offset)
                    self.assertTrue(row["pickup_local"].endswith(offset))
                    self.assertTrue(row["arrival_day_match"])
                    self.assertEqual(row["assumptions"]["exit_walk_min"], 12)
                    self.assertNotIn("route", row)
                    self.assertNotIn("landing_london", row)
                    timed = self.call("predict_pickup", dict(airport=code, terminal=terminal,
                                      landing=direct["landing_local"], passport="GB", checked_bags=True))
                    self.assertEqual(timed["source"], "estimate")
                    self.assertEqual(timed["range_local"][0], timed["be_there"])
                    self.assertLess(timed["be_there"], timed["pickup_local"])
                    self.assertLess(timed["pickup_local"], timed["range_local"][1])
                    self.assertTrue(timed["pickup_local"].endswith(offset))
                    self.assertNotIn("pickup_london", timed)
                    self.assertNotIn("passport_assumption", timed)
                    for tool, params in [("line_status", {}), ("plan_trip",dict(terminal=terminal,
                            destination="Hotel", landing=direct["landing_local"])),
                            ("find_flights",dict(origin="PVG",date="2026-12-24", mode="door_to_door"))]:
                        blocked = self.call(tool, dict(params, airport=code))
                        self.assertEqual(blocked["public_transport"], "Coming soon")
                    leg = dict(flight="EX12", origin="PVG", destination=code, terminal=terminal,
                               departure_local=direct["departure_local"], arrival_local=direct["landing_local"],
                               source="sample ticket")
                    ticket = self.call("flight_info", dict(airport=code, flight_number="EX12",
                                       date="2026-12-24", scheduled_legs=[leg]))
                    self.assertEqual(ticket["matches"][0]["destination"], code)
                    legacy = self.call("find_flights", dict(origin="Shanghai", airport=code,
                            date="2026-12-24", scheduled_legs=[leg], arrive_by=criteria["arrive_by"],
                            mode="airport_arrival"))
                    self.assertTrue(legacy["latest_that_works"]["pickup_local"].endswith(offset))
                    self.assertEqual(legacy["latest_that_works"]["immigration"]["status"],
                                     "uncalibrated" if modelled else "provisional")
                    self.assertEqual(self.call("flight_info",dict(self.args,airport=code))["reason"],
                                     usage.PAID_AUTH_REQUIRED)
        self.request.assert_not_called()

    def test_hub_pickup_allowances_and_missing_terminal(self):
        args = dict(airport="SIN",landing="2026-12-24 23:35",checked_bags=True,taxi_min=0,
                    border_queue_min=0,deplane_min=10,border_walk_min=5,bags_ready_min=40,exit_walk_min=5)
        pickup = self.call("predict_pickup", args)
        self.assertFalse(pickup["terminal_confirmed"])
        self.assertEqual(pickup["pickup_local"], "2026-12-25T00:20+08:00")
        self.assertEqual(pickup["range_margin_min"], 30)
        self.assertEqual(pickup["steps"][-2]["minutes"], 25)
        no_bags = self.call("predict_pickup", dict(args, terminal="Terminal 2", checked_bags=False,
                            assistance=True, assistance_min=10))
        self.assertEqual(no_bags["terminal"], "T2")
        self.assertEqual(no_bags["pickup_local"], "2026-12-25T00:05+08:00")
        self.assertEqual(no_bags["range_margin_min"], 20)
        for changed in [dict(terminal="T9"),dict(border_queue_min=-1),dict(assistance=True),
                        dict(landing="2026-12-24 23:35+04:00")]:
            self.assertEqual(self.call("predict_pickup",dict(args,**changed))["source"],"input")
        self.request.assert_not_called()

    def test_hub_status_to_pickup_uses_arrival_local_date(self):
        day = datetime.now(timezone.utc).astimezone(ZoneInfo("Asia/Dubai")).date()
        previous = (day - timedelta(days=1)).isoformat()
        self.request.return_value.json.return_value = {"data":[
            dict(flight="EK303", dest_icao="OMDB", eta=previous+"T20:20:00Z")]}
        args = dict(flight_number="EK303", airport="DXB", confirmed=True, date=day.isoformat(),
                    baseline_landing=day.isoformat()+" 00:00")
        self.assertEqual(self.call("flight_info", args)["reason"], usage.PAID_AUTH_REQUIRED)
        self.request.assert_not_called()
        status = self.call("flight_info", args, "alpha")
        self.assertEqual(status["landing"], day.isoformat()+"T00:20+04:00")
        self.assertEqual(status["change_min"], 20)
        self.assertTrue(self.call("flight_info", args)["cached"])
        pickup = self.call("predict_pickup", dict(airport="DXB", terminal="T3", landing=status["landing"]))
        self.assertEqual(pickup["immigration"]["border_local"], day.isoformat()+"T01:00+04:00")
        expected = datetime.fromisoformat(status["landing"]) + timedelta(
            minutes=50 + pickup["immigration"]["clearance_min"])
        self.assertEqual(pickup["pickup_local"], expected.isoformat(timespec="minutes"))
        self.assertEqual(self.request.call_count, 1)

    def test_gulf_channel_survives_search_without_sending_it_to_providers(self):
        found = self.call("find_flights", dict(origin="PVG", airport="AUH", date="2026-12-24",
                          mode="airport_arrival", egate=True, via=["DOH"], route_outcomes={"DOH-AUH":"unavailable"},
                          route_legs=[dict(flight="EX12", origin="PVG", destination="AUH",
                          departure_local="2026-12-24 08:00", arrival_local="2026-12-24 12:00",
                          source="https://example.org/schedule")], providers=["Trip.com", "Booking.com"]))
        self.assertNotIn("egate", json.dumps(found["search_plan"]))
        search = found["search"]
        self.assertIs(search["egate"], True)
        search["attempts"] = [dict(id=k, provider="Booking.com" if k.startswith("Booking.com:") else "Trip.com",
                                   status="results" if k=="direct-AUH" else "empty")
                              for k in found["search_plan"]]
        offer = dict(airport="AUH", flights="EX12", fare=250, provider="Trip.com", origin="PVG",
                     departure_local="2026-12-24 08:00", landing_local="2026-12-24 12:00")
        compare = dict(search=search, itineraries=[offer])
        result = self.call("compare_itineraries", compare)
        self.assertEqual(result["recommended_offer"]["immigration"]["processing_seconds"], 20)
        row = result["results"][0]
        self.assertIsNone(row["terminal"])
        self.assertFalse(row["terminal_confirmed"])
        self.assertEqual(row["immigration"]["channel"], "eGate")
        self.assertEqual(row["immigration"]["terminal"], "A")
        updated = self.call("compare_itineraries", dict(compare, egate=False))
        self.assertEqual(updated["recommended_offer"]["immigration"]["channel"], "staffed")
        self.assertFalse(updated["recommended_offer"]["immigration"]["channel_assumed"])
        self.request.assert_not_called()

    def test_gulf_queue_changes_deadline_and_unavailable_model_is_not_recommended(self):
        offer = dict(airport="DXB", origin="PVG", flights="EX103", terminal="T3", fare=120,
                     departure_local="2026-12-23 18:00", landing_local="2026-12-24 00:50")
        args = dict(itineraries=[offer], mode="airport_arrival", arrive_by="2026-12-24 01:55",
                    buffer_min=0, late_margin_min=0)
        def estimate(ap, terminal, at_border, egate):
            self.assertEqual(at_border.isoformat(timespec="minutes"), "2026-12-24T01:30+04:00")
            return dict(status="uncalibrated", channel="eGate" if egate else "staffed",
                        clearance_min=1 if egate else 21)
        with patch.object(c.gulf_queue, "estimate", side_effect=estimate):
            desk = self.call("compare_itineraries", args)
            self.assertIsNone(desk["recommended_offer"])
            self.assertEqual(desk["results"][0]["slack_min"], -6)
            gate = self.call("compare_itineraries", dict(args, egate=True))
            self.assertEqual(gate["recommended_offer"]["slack_min"], 14)
        with patch.object(c.gulf_queue, "estimate", side_effect=c.gulf_queue.QueueUnavailable("overload")):
            result = self.call("compare_itineraries", args)
            self.assertIsNone(result["recommended_offer"])
            self.assertEqual(result["results"][0]["status"], "unavailable")
            self.assertEqual(result["errors"][0]["source"], "border model")
            self.assertEqual(self.call("compare_itineraries", dict(args, mode="flights_only"))["recommended"], "EX103")
        self.request.assert_not_called()

    def test_public_free_tools_and_ticket(self):
        for token in (None, "unknown"):
            self.assertEqual(self.call("check_passport", {}, token)["queue"], "Standard staffed queue assumed")
        self.assertTrue(self.call("find_flights", {"origin": "Beijing", "date": self.day})["flights"])
        legs = [dict(flight="BA298", origin="ORD", destination="LHR", terminal="T5", source="ticket",
                     departure_local="2026-12-23 19:00", arrival_local="2026-12-24 09:00")]
        ticket = self.call("flight_info", dict(flight_number="BA298", date="2026-12-24", scheduled_legs=legs))
        self.assertEqual(ticket["matches"][0]["flight"], "BA298")
        with patch.object(c.gp, "station_origin", return_value="fixture"), patch.object(
                c.tfl, "journey", return_value={"journeys": [ride()]}), patch.object(
                c.tfl, "line_status", side_effect=report):
            plan = self.call("plan_trip", dict(airport="LHR", terminal="T2", landing="2026-12-24 05:00",
                                               destination="London Bridge", arrive_by="10:00"))
            self.assertEqual(plan["options"][0]["get_off_at"], "London Bridge")
            self.assertEqual(self.call("line_status", {"airport": "LGW"})["avoid_lines"], ["gatwick-express"])
        self.request.assert_not_called()

    def test_only_valid_bearer_can_spend(self):
        for token in (None, "wrong", "alpha-extra", "Bearer alpha"):
            self.assertEqual(self.call("flight_info", self.args, token)["reason"], usage.PAID_AUTH_REQUIRED)
        self.request.assert_not_called()
        with usage.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM quotas").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM daily WHERE source='FR24'").fetchone()[0], 0)

    def test_no_tokens_fail_closed_for_paid_calls_only(self):
        with patch.dict(os.environ, {"TESTER_TOKENS": ""}):
            with TestClient(c.http_app(), base_url="http://localhost:8000") as client:
                with patch.object(self, "client", client):
                    self.assertTrue(self.call("check_passport", {"egate": True})["egate_eligible"])
                    self.assertEqual(self.call("flight_info", self.args, "alpha")["reason"], usage.PAID_AUTH_REQUIRED)
        self.request.assert_not_called()

    def test_disabled_fr24_does_not_block_planning(self):
        with patch.dict(os.environ, {"FR24_MODE": "disabled"}):
            self.assertEqual(self.call("flight_info", self.args)["reason"], "live status is not configured")
            pickup = self.call("predict_pickup", dict(airport="LHR", terminal="T5", landing=self.day+" 10:00",
                                                        exit_walk_min=8, border_queue_min=10))
            self.assertIsNotNone(pickup["be_there"])
        self.request.assert_not_called()

    def test_arrival_and_hotel_over_mcp(self):
        args = dict(airport="LHR", terminal="T2", landing="2026-12-24 07:10", flight_number="CA847",
                    exit_walk_min=20, checked_bags=True, border_queue_min=25)
        pickup = self.call("predict_pickup", args)
        self.assertLess(pickup["exit_local"], pickup["pickup_local"])
        transfer = dict(minutes=50, upper_minutes=60, source="Test route")
        door = self.call("plan_trip", dict(args, destination="Test Hotel", transport="car", transfer=transfer))
        self.assertEqual(door["kind"], "door")
        request = dict(airport="LHR", hotel_name="Test Hotel", transport="car",
                       pickup_range=pickup["range_local"], transfer=transfer)
        self.assertEqual(self.call("check_hotel_arrival", request)["kind"], "lookup")
        info = dict(name="Test Hotel", url="https://www.booking.com/hotel/gb/test.html",
                    checkin_checkout_times=dict(checkin_from="15:00", checkin_to="23:00", checkout_to="11:00"))
        result = self.call("check_hotel_arrival", dict(request, booking_details=info))
        self.assertEqual(result["hotel_range"], door["destination_range"])
        self.assertEqual(result["status"], "early")
        self.assertEqual(result["policy"]["checkin_to"], "23:00")
        self.assertEqual(self.call("check_hotel_arrival", dict(request, lookup_complete=True))["status"], "unknown")

    def test_cached_widget_addresses_still_render(self):
        def request(method, **params):
            response = self.client.post("/mcp", headers={"Accept": "application/json, text/event-stream"},
                json=dict(jsonrpc="2.0", id=9, method=method, params=params))
            self.assertEqual(response.status_code, 200)
            return response.json()

        listed = request("resources/list")["result"]["resources"]
        self.assertEqual({r["uri"] for r in listed}, {c.FORM_URI, c.RESULTS_URI, c.ARRIVAL_URI})
        for kind, versions, current in (("traveller", range(1, c.WIDGET_VERSIONS["traveller"]), c.FORM_URI),
                                        ("results", range(1, 5), c.RESULTS_URI)):
            canonical, = request("resources/read", uri=current)["result"]["contents"]
            for version in versions:
                old = f"ui://triplanner/{kind}-v{version}.html"
                with self.subTest(uri=old):
                    resource, = request("resources/read", uri=old)["result"]["contents"]
                    self.assertEqual(resource, dict(canonical, uri=old))
        for invalid in ("ui://triplanner/traveller-v999.html", "ui://other/results-v4.html",
                        "ui://triplanner/unknown-v1.html", "ui://triplanner/traveller-v5.html?extra=1"):
            with self.subTest(invalid=invalid):
                self.assertEqual(request("resources/read", uri=invalid)["error"]["code"], -32602)

    def test_missing_form_does_not_claim_success(self):
        result = self.call("show_traveller_form", dict(origin="Shanghai", destination_city="London",
                                                       mode="flights_only"))
        self.assertEqual(result["destination_city"], "London")
        self.assertFalse(result["departure_date"] or result["arrival_date"])
        self.assertIn("Display is unconfirmed", result["instructions"])
        self.assertIn("text reply", result["instructions"])

    def test_schema_and_connector_payload(self):
        response = self.client.post("/mcp", headers={"Accept": "application/json, text/event-stream"},
            json=dict(jsonrpc="2.0", id=3, method="tools/list"))
        tools = response.json()["result"]["tools"]
        self.assertEqual(len(tools), 10)
        for name in ("predict_pickup", "plan_trip", "check_hotel_arrival"):
            tool = next(t for t in tools if t["name"] == name)
            self.assertEqual(tool["_meta"]["ui"]["resourceUri"], c.ARRIVAL_URI)
        card = self.client.post("/mcp", headers={"Accept": "application/json, text/event-stream"},
            json=dict(jsonrpc="2.0", id=2, method="resources/read", params=dict(uri=c.ARRIVAL_URI)))
        html = card.json()["result"]["contents"][0]["text"]
        for text in ("ui/message", "ui/notifications/tool-result", "Check hotel arrival", "Draft chauffeur message"):
            self.assertIn(text, html)
        self.assertNotIn('type="time"', html)
        self.assertNotIn("INLINE_HOST", html)
        discovery = next(t for t in tools if t["name"] == "find_flights")
        self.assertEqual(discovery["_meta"]["ui"]["visibility"], ["model", "app"])
        self.assertTrue(discovery["_meta"]["openai/widgetAccessible"])
        self.assertEqual(discovery["_meta"]["ui"]["resourceUri"], c.RESULTS_URI)
        self.assertEqual(discovery["_meta"]["openai/outputTemplate"], c.RESULTS_URI)
        self.assertTrue({"route_legs","route_outcomes","scheduled_legs"} <= discovery["inputSchema"]["properties"].keys())
        form = next(t for t in tools if t["name"] == "show_traveller_form")
        uri = form["_meta"]["ui"]["resourceUri"]
        response = self.client.post("/mcp", headers={"Accept": "application/json, text/event-stream"},
            json=dict(jsonrpc="2.0", id=4, method="resources/read", params=dict(uri=uri)))
        ui = response.json()["result"]["contents"][0]
        self.assertEqual(ui["mimeType"], "text/html;profile=mcp-app")
        for text in ("tools/call", "find_flights", "ui/message", "Confirm and search", "ui/initialize", "ui/notifications/tool-result"):
            self.assertIn(text, ui["text"])
        for text in ("Coming soon", "All supported airports", "LHR LGW STN LTN LCY SEN"):
            self.assertIn(text, ui["text"])
        self.assertEqual(self.call("show_traveller_form", dict(airport="LTN"))["supported_airports"],
                         ["LGW", "LHR"])
        prefill = self.call("show_traveller_form", dict(origin="Shanghai", destination="London Bridge",
                            arrive_by="2026-12-24 10:00"))
        self.assertEqual(prefill["departure_date"], "")
        self.assertIsNone(prefill["egate"])
        self.assertIsNone(prefill["checked_bags"])
        self.assertEqual(prefill["destination"], "London Bridge")
        self.assertIn("check_search_coverage", {t["name"] for t in tools})
        self.assertTrue(all(t["annotations"]["readOnlyHint"] for t in tools))
        offer = dict(flights="ZZ1", origin="PVG", airport="LHR", terminal="T2",
                     departure_local="2026-12-23 22:10", landing_london="2026-12-24 05:00", fare=1400)
        with patch.object(c.gp, "station_origin", return_value="fixture"), patch.object(
                c.tfl, "journey", return_value={"journeys": [ride()]}):
            result = self.call("compare_itineraries", dict(itineraries=[offer], destination="hotel",
                               departure_date="2026-12-23", rank_by="duration"))
        self.assertEqual(result["recommended"], "ZZ1")
        self.assertEqual(result["results"][0]["duration_min"], 890)
        self.assertIsNone(result["results"][0]["slack_min"])

    def test_flexible_dates_and_hubs(self):
        args = dict(providers=["Trip.com"], origin="Shanghai", arrive_by="2026-12-24 10:00", checked_bags=True)
        found = self.call("find_flights", args)
        plan = timetable_tasks(found)
        self.assertEqual(set(found["departure_dates"]), {"2026-12-23", "2026-12-24"})
        for day in found["departure_dates"]:
            for key in ("DXB-LHR", "AUH-LHR", "DOH-LGW", "direct-LGW"):
                self.assertEqual(plan[day+"/"+key]["criteria"]["departure_date"], day)
        fixed = self.call("find_flights", dict(args, date="2026-12-23"))
        self.assertEqual(fixed["departure_dates"], ["2026-12-23"])
        self.assertIn("direct-LGW", timetable_tasks(fixed))
        self.assertEqual(self.call("find_flights", dict(args, arrive_by="2027-01-01 10:00"))["departure_dates"],
                         ["2027-01-01", "2026-12-31"])
        search = found["search"]
        hits = {"2026-12-23/direct-LGW", "2026-12-24/direct-LGW", "2026-12-23/DOH-LHR"}
        search["attempts"] = [dict(id=k, status="results" if k in hits else "empty") for k in plan]
        search["attempts"].append(dict(id="2026-12-23/DXB-LGW", status="failed", detail="timeout"))
        wed = dict(source_url="https://example.org/schedule", origin="PVG", flights="CA847", airport="LGW", terminal="N", fare=400,
                   departure_local="2026-12-23 02:25", landing_london="2026-12-23 07:10")
        thu = dict(wed, departure_local="2026-12-24 02:25", landing_london="2026-12-24 07:10", fare=500)
        doh = dict(source_url="https://example.org/schedule", origin="PVG", flights="QR869 QR103", airport="LHR", terminal="T4", fare=450,
                   departure_local="2026-12-23 18:20", landing_london="2026-12-24 05:55",
                   hub="DOH", hub_arrival_local="2026-12-23 23:50", hub_departure_local="2026-12-24 01:20")
        compare = dict(search=search, itineraries=[wed, doh], destination="SE1 1TL", checked_bags=True)
        self.assertIn("2026-12-24/direct-LGW", self.call("compare_itineraries", compare)["reason"])
        compare["itineraries"].append(thu)
        def route(ap, terminal, landing, *args, **kwargs):
            return dict(options=[dict(meets_buffer=True, slack_min=44, arrive="09:16",
                        arrive_date=landing.date().isoformat())], airside=[], destination_matched=None,
                        alternative_places=[], verdict="OK")
        with patch.object(c.gp, "plan", side_effect=route):
            result = self.call("compare_itineraries", compare)
            pick = result["recommended_offer"]
            self.assertEqual(pick["departure_local"], "2026-12-24 02:25")
            self.assertIn("Wed 23 Dec 2026", pick["midnight_reminder"])
            self.assertEqual(pick["arrive_date"], "2026-12-24")
            self.assertEqual(result["summary"]["unique_offers"], 3)
            hubs = result["hub_outcomes"]
            self.assertEqual(hubs["DOH"]["best"]["status"], "review")
            self.assertEqual(hubs["DXB"]["searches"]["published schedules:2026-12-23/DXB-LGW"], "failed")
            self.assertEqual(hubs["AUH"]["searches"]["published schedules:2026-12-23/AUH-LHR"], "empty")
            cheap = self.call("compare_itineraries", dict(compare, rank_by="cost"))
            self.assertEqual(cheap["recommended_offer"]["departure_local"], wed["departure_local"])
        self.request.assert_not_called()

    def test_widget_and_all_27_offers_without_a_hotel(self):
        def rpc(method, **params):
            response = self.client.post("/mcp", headers={"Accept": "application/json, text/event-stream"},
                json=dict(jsonrpc="2.0", id=1, method=method, params=params))
            return response.json()["result"]
        tools = {t["name"]: t for t in rpc("tools/list")["tools"]}
        compare = tools["compare_itineraries"]
        self.assertNotIn("destination", compare["inputSchema"]["required"])
        uri = compare["_meta"]["ui"]["resourceUri"]
        self.assertNotEqual(uri, tools["show_traveller_form"]["_meta"]["ui"]["resourceUri"])
        widget, = rpc("resources/read", uri=uri)["contents"]
        self.assertEqual(widget["mimeType"], "text/html;profile=mcp-app")
        self.assertIn("hub_outcomes", widget["text"])
        self.assertIn("ui/notifications/tool-result", widget["text"])
        found = self.call("find_flights", dict(providers=["Trip.com"], origin="Shanghai", date="2026-12-24", checked_bags=True,
                          passengers=dict(adults=2, children=1), mode="flights_only"))
        search = found["search"]
        args = dict(search=search, party_size=3, checked_bags=True, itineraries=[])
        pending = self.call("compare_itineraries", args)
        self.assertEqual(pending["hub_outcomes"]["DXB"]["searches"]["published schedules:DXB-LHR"], "pending")
        search["attempts"] = [dict(id=k, status="results" if k in
                              {"general-LHR", "direct-LHR", "DXB-LHR", "DOH-LHR", "HKG-LHR"} else "empty")
                              for k in timetable_tasks(found)]
        search["attempts"].append(dict(id="SIN-LGW", status="failed", detail="timeout"))
        first = self.call("check_search_coverage", dict(search=search))
        self.assertEqual([r["id"] for r in first["retry_searches"]], ["SIN-LGW"])
        search["attempts"].append(dict(id="SIN-LGW", status="failed", detail="timeout again"))
        self.assertEqual(self.call("check_search_coverage", dict(search=search))["retry_searches"], [])
        offers = args["itineraries"]
        for i in range(27):
            offer = dict(source_url="https://example.org/schedule", origin="PVG", airport="LHR", flights=f"EX{i+100}",
                         departure_local="2026-12-24 11:10", landing_local="2026-12-25 06:30",
                         fare=1100+i, fare_scope="party_total")
            if i >= 6:
                hub = ["DXB", "DOH", "HKG", "ATH"][i % 4]
                offer.update(flights=offer["flights"]+" EX999", hub=hub,
                             hub_arrival_local="2026-12-24 21:30", hub_departure_local="2026-12-24 23:20",
                             minimum_connection_min=None if hub == "HKG" else 60)
                if hub == "ATH":
                    offer.update(minimum_connection_min=180)
            offers.append(offer)
        offers.append(dict(offers[0], fare=80, fare_scope="per_person"))
        offers[4].update(fare=70, fare_scope="unknown")
        result = self.call("compare_itineraries", args)
        self.assertEqual(result["summary"]["unique_offers"], 22)
        self.assertEqual(result["summary"]["outside_network"], 5)
        self.assertEqual(result["summary"]["duplicates_removed"], 1)
        self.assertTrue(all(not r["hub"] for r in result["results"][:5]))
        self.assertEqual(result["recommended_offer"]["fare"], 1100)
        self.assertEqual(result["recommended_offer"]["fare_scope"], "party_total")
        self.assertTrue(all(not r.get("route") for r in result["results"]))
        hubs = result["hub_outcomes"]
        self.assertEqual(set(hubs), {"AUH", "DXB", "DOH", "HKG", "SIN"})
        self.assertEqual(hubs["DXB"]["best"]["status"], "eligible")
        self.assertEqual(hubs["HKG"]["best"]["status"], "review")
        self.assertFalse(any(row.get("hub") == "ATH" for row in result["results"]))
        self.assertEqual(hubs["SIN"]["searches"]["published schedules:SIN-LGW"], "failed")
        self.assertEqual(hubs["AUH"]["searches"]["published schedules:AUH-LHR"], "empty")
        self.assertEqual(len(self.call("compare_itineraries", dict(args, search=None))["results"]), 27)
        self.request.assert_not_called()

    def test_tight_arrival_cannot_win_and_landing_deadline_is_local(self):
        wed = dict(origin="PVG", flights="CA847", airport="LGW", terminal="N", fare=500,
                   departure_local="2026-12-23 02:25", landing_london="2026-12-23 07:10")
        thu = dict(wed, departure_local="2026-12-24 02:25", landing_london="2026-12-24 07:10", fare=300)
        late = dict(thu, flights="ZZ100", landing_london="2026-12-24 10:40")
        def route(ap, terminal, landing, *args, **kwargs):
            return dict(options=[dict(meets_buffer=landing.day==23, slack_min=4,
                        arrive_date=landing.date().isoformat())], airside=[], destination_matched=None,
                        alternative_places=[], verdict="Tight")
        with patch.object(c.gp, "plan", side_effect=route) as plan:
            result = self.call("compare_itineraries", dict(itineraries=[wed,thu,late], destination="SE1 1TL",
                               arrive_by="2026-12-24 10:00"))
            self.assertEqual(plan.call_count, 2)
            self.assertFalse(result["recommended_offer"]["arrival_day_match"])
            self.assertEqual(result["recommended_offer"]["departure_local"], wed["departure_local"])
            self.assertEqual(result["summary"]["excluded"], 2)

    def test_trip_search_coverage_over_mcp(self):
        found = self.call("find_flights", dict(providers=["Trip.com"], origin="Beijing", date="2026-12-23",
            passengers=dict(adults=1, children=1), checked_bags=True, passport="Chinese"))
        plan, search = timetable_tasks(found), found["search"]
        self.assertEqual(set(plan), {"general-LHR", "general-LGW", "direct-LHR", "direct-LGW",
                                     "DXB-LHR", "DXB-LGW", "AUH-LHR", "DOH-LHR", "DOH-LGW",
                                     "HKG-LHR", "SIN-LHR", "SIN-LGW"})
        self.assertNotIn("Chinese", json.dumps([plan, search]))
        for key, args in plan.items():
            criteria = args["criteria"]
            self.assertEqual(criteria["origin"], "Beijing")
            self.assertEqual(criteria["arrival"], key.split("-")[1])
            self.assertEqual(criteria["departure_date"], "2026-12-23")
            self.assertEqual(criteria["passengers"], dict(adults=1, children=1, infants=0))
            self.assertTrue(criteria["checked_bags"])
        self.assertTrue(plan["direct-LGW"]["criteria"]["non_stop_only"])
        self.assertEqual(plan["DXB-LHR"]["criteria"]["transfers"], 1)
        self.assertEqual(plan["DXB-LHR"]["criteria"]["transfer_airport"], "DXB")
        self.assertEqual(plan["AUH-LHR"]["criteria"]["transfer_airport"], "AUH")
        search["attempts"].append(dict(id="general-LHR", status="results"))
        check = self.call("check_search_coverage", dict(search=search))
        self.assertEqual({k.rpartition(":")[2] for k in check["pending"]}, set(plan) - {"general-LHR"})
        self.assertFalse(check["ready_to_compare"])
        self.assertEqual(check["next_request"], plan[check["pending"][0].rpartition(":")[2]]["criteria"])
        direct = dict(source_url="https://example.org/schedule", origin="PEK", flights="CA937", airport="LHR", terminal="T2", fare=1100,
                      departure_local="2026-12-23 14:30", landing_london="2026-12-23 17:50")
        def connection(flights, origin, hub, depart, arrive, onward, land, fare):
            return dict(source_url="https://example.org/schedule", origin=origin, flights=flights, airport="LHR", terminal="T3", fare=fare,
                        departure_local="2026-12-23 "+depart, landing_london=land,
                        hub=hub, hub_arrival_local=arrive, hub_departure_local=onward)
        offers = [direct, connection("EY889 EY061", "PKX", "AUH", "20:00", "2026-12-24 01:05",
                  "2026-12-24 02:45", "2026-12-24 06:40", 760),
                  connection("HU7167 GS7965", "PEK", "CKG", "08:15", "2026-12-23 11:00",
                  "2026-12-23 15:00", "2026-12-23 19:00", 736)]
        args = dict(search=search, itineraries=offers, destination="The Shard", arrive_by="2026-12-24 10:00",
                    currency="USD", party_size=2, checked_bags=True)
        blocked = self.call("compare_itineraries", args)
        self.assertIsNone(blocked["recommended"])
        self.assertIn("published schedules:DXB-LHR", blocked["coverage"]["pending"])
        hits = {"direct-LHR", "AUH-LHR", "DXB-LHR"}
        search["attempts"].extend(dict(id=k, status="results" if k in hits else "empty")
                                  for k in plan if k != "general-LHR")
        missing = self.call("compare_itineraries", args)
        self.assertEqual(missing["source"], "input")
        self.assertIn("DXB-LHR", missing["reason"])
        offers.extend([dict(direct, fare=1080), dict(offers[1], flights="EY889 + EY61"),
                       connection("EK307 EK001", "PEK", "DXB", "00:40", "2026-12-23 05:30",
                                  "2026-12-23 07:45", "2026-12-23 11:40", 964)])
        self.assertTrue(self.call("check_search_coverage", dict(search=search))["complete"])
        with patch.object(c.gp, "plan", return_value=dict(options=[dict(meets_buffer=True, slack_min=45)],
                          airside=[], destination_matched="The Shard", alternative_places=[], verdict="OK")) as route:
            result = self.call("compare_itineraries", args)
            self.assertEqual(route.call_count, 3)
        self.assertEqual(result["recommended"], "CA937")
        self.assertEqual(result["results"][0]["fare"], 1080)
        self.assertEqual(result["summary"], dict(unique_offers=3, duplicates_removed=2, eligible=1,
                         review=2, excluded=0, unavailable=0, different_date=0, meets_buffer=3, outside_network=1))
        self.assertEqual(self.call("compare_itineraries", dict(args, party_size=1))["source"], "input")
        self.request.assert_not_called()

    def test_switch_providers_and_keep_hotel_work_separate(self):
        found = self.call("find_flights", dict(origin="Beijing", airport="LHR", date="2026-12-23",
                          via=["DXB"], route_legs=london_legs(), providers=["Booking.com"], checked_bags=True))
        connection = "2026-12-23/DXB-LHR-PEK-2026-12-23"
        self.assertEqual(set(found["search_plan"]), {"Booking.com:direct-LHR", "Booking.com:"+connection})
        search = found["search"]
        search["attempts"] = [dict(id=connection, provider="booking", status="unsupported"),
                              dict(id="direct-LHR", provider="Expedia", status="empty")]
        hotel = dict(destination="London", check_in="2026-12-24", check_out="2026-12-26", adults=2,
                     providers=["Booking.com", "Expedia"],
                     attempts=[dict(id="hotel", provider="Expedia", status="results")])
        review = self.call("check_search_coverage", dict(search=search, hotel=hotel))
        self.assertFalse(review["ready_to_compare"])
        self.assertEqual(set(review["pending"]), {"Booking.com:direct-LHR",
                                                 "Expedia:"+connection, "Booking.com:hotel"})
        self.assertEqual(review["gaps"][0]["status"], "unsupported")
        self.assertEqual(review["gaps"][0]["id"], connection)
        jobs = {(j["provider"], j["id"]): j for j in review["pending_searches"]}
        self.assertEqual(jobs["Booking.com", "hotel"]["tool"], "accommodations_search_v2")
        self.assertEqual(jobs["Booking.com", "hotel"]["criteria"]["adults"], 2)
        self.assertIsNone(jobs["Booking.com", "direct-LHR"]["tool"])
        self.assertTrue(jobs["Booking.com", "direct-LHR"]["criteria"]["non_stop_only"])
        self.assertTrue(jobs["Booking.com", "direct-LHR"]["criteria"]["checked_bags"])
        self.assertIsNone(jobs["Expedia", connection]["tool"])
        self.assertEqual(jobs["Expedia", connection]["criteria"]["transfer_airport"], "DXB")
        self.assertNotIn("Trip.com", str(review))
        search["attempts"].append(dict(id="Booking.com:direct-LHR", status="empty"))
        search["attempts"].append(dict(id="*", provider="expedia.com", status="unavailable"))
        hotel["attempts"].append(dict(id="hotel", provider="Booking.com", status="empty"))
        done = self.call("check_search_coverage", dict(search=search, hotel=hotel))
        self.assertEqual(done["pending"], [])
        self.assertTrue(done["ready_to_compare"])
        self.assertFalse(done["complete"])
        self.assertIn("Expedia:direct-LHR", done["empty"])
        self.assertIn("Expedia:hotel", done["completed"])
        self.assertEqual(sum(g["status"] == "unavailable" for g in done["gaps"]), 1)
        self.request.assert_not_called()

    def test_hotel_only_and_other_native_plugins(self):
        hotel = dict(destination="London", check_in="2026-12-24", check_out="2026-12-27",
                     providers=["Expedia", "Trip.com", "Other Travel"])
        review = self.call("check_search_coverage", dict(hotel=hotel))
        self.assertEqual(set(review["pending"]), {"Expedia:hotel", "hotel", "other travel:hotel"})
        self.assertTrue(all(job["kind"] == "hotel" for job in review["pending_searches"]))
        hotel["attempts"] = [dict(id="hotel", provider=p, status="results") for p in hotel["providers"]]
        self.assertTrue(self.call("check_search_coverage", dict(hotel=hotel))["complete"])
        self.assertEqual(self.call("check_search_coverage", dict(hotel=dict(hotel,
                         check_out=hotel["check_in"])))["source"], "input")
        hotel["attempts"] = [dict(id="direct-LHR", provider="Expedia", status="empty")]
        self.assertEqual(self.call("check_search_coverage", dict(hotel=hotel))["source"], "input")
        self.request.assert_not_called()

    def test_cross_provider_hits_checked_before_deduplication(self):
        search = self.call("find_flights", dict(origin="Beijing", date="2026-12-23", airport="LHR",
                           via=["DXB"], route_outcomes={"DXB-LHR":"empty"}, route_legs=london_legs()[:1], providers=["Trip.com", "Booking.com"]))["search"]
        search["attempts"] = [dict(id="direct-LHR", provider=p, status="results") for p in search["providers"]]
        offer = dict(flights="CA937", origin="PEK", airport="LHR", terminal="T2", fare=550,
                     departure_local="2026-12-23 14:30", landing_london="2026-12-23 17:50", provider="Trip.com")
        args = dict(search=search, itineraries=[offer], destination="London Bridge", currency="USD")
        bad = self.call("compare_itineraries", args)
        self.assertIn("Booking.com:direct-LHR", bad["reason"])
        args["itineraries"].append(dict(offer, provider="Booking.com", fare=530))
        with patch.object(c.gp, "plan", return_value=dict(options=[dict(meets_buffer=True, slack_min=None)],
                          airside=[], destination_matched="London Bridge", alternative_places=[], verdict="OK")) as plan:
            answer = self.call("compare_itineraries", args)
            self.assertEqual(plan.call_count, 1)
        self.assertEqual(answer["summary"]["duplicates_removed"], 1)
        self.assertEqual(answer["results"][0]["provider"], "Booking.com")
        self.assertEqual(answer["results"][0]["fare"], 530)
        self.request.assert_not_called()

    def test_failure_no_estimate(self):
        self.request.side_effect = requests.Timeout()
        self.assertEqual(self.call("flight_info", self.args, "alpha"),
                         dict(source="FR24", reason="flight status unavailable"))

    def test_shared_cache_and_caps(self):
        self.request.return_value.json.return_value = {"data": [
            dict(flight="BA298", dest_iata="LHR", eta=self.day+"T09:30:00Z"),
            dict(flight="BA299", dest_iata="LHR", eta=self.day+"T11:30:00Z")]}
        self.assertFalse(self.call("flight_info", self.args, "alpha")["cached"])
        cached = self.call("flight_info", self.args)
        self.assertTrue(cached["cached"])
        self.assertIn("cached", cached["source"])
        self.assertTrue(self.call("flight_info", self.args, "beta")["cached"])
        two = dict(self.args, flight_number="BA299")
        self.assertEqual(self.call("flight_info", two)["reason"], usage.PAID_AUTH_REQUIRED)
        limited = self.call("flight_info", two, "alpha")
        self.assertEqual(limited["reason"], usage.LIMIT)
        self.assertIn(limited["fallback"]["source"], ["model", "historic"])
        self.assertFalse(self.call("flight_info", two, "beta")["cached"])
        with patch.dict(os.environ, {"PER_TOKEN_DAILY_CAP": "10"}), patch.object(live, "monotonic", return_value=10**13):
            self.assertEqual(self.call("flight_info", self.args)["reason"], usage.PAID_AUTH_REQUIRED)
            self.assertEqual(self.call("flight_info", self.args, "alpha")["reason"], usage.LIMIT)
        self.assertEqual(self.request.call_count, 2)
        with usage.transaction() as db:
            self.assertEqual(db.execute("SELECT calls, credits FROM daily WHERE source='FR24'").fetchone(), (2, 32))

    def test_fresh_session_driver_recheck(self):
        # Ticket baseline, origin, local date, walk and bags all come from the standalone task.
        with patch.dict(os.environ, {"PER_TOKEN_DAILY_CAP": "2"}):
            self.request.side_effect = [Mock(**{"json.return_value": {"data": []}}), Mock(**{
                "json.return_value": {"data": [dict(flight="BA298", dest_icao="EGLL", flight_ended=True,
                                                     datetime_landed=self.day+"T09:30:00Z")]}})]
            result = self.call("flight_info", dict(self.args, baseline_landing=self.day+" 09:00",
                                departure_local=self.day+" 01:00", origin="ORD"), "alpha")
        self.assertTrue(result["changed_15_min"])
        self.assertEqual(result["status"], "landed")
        self.assertIn("19:00", result["recheck_start"])
        with patch.object(c.tfl, "line_status", side_effect=report):
            self.assertFalse(self.call("line_status", {"airport": "LHR"})["avoid_lines"])
        pickup = self.call("predict_pickup", dict(airport="LHR", terminal="T5", landing=result["landing"],
                           exit_walk_min=8, checked_bags=True, egate=True))
        self.assertIsNotNone(pickup["be_there"])

    def test_logs_redacted(self):
        with self.assertLogs("triplanner", "INFO") as logs:
            self.call("check_passport", {"nationality": "Chinese"}, "alpha")
        self.assertNotIn("Chinese", str(logs.output))
        self.assertNotIn("alpha", str(logs.output))
        self.assertEqual(set(json.loads(logs.records[0].getMessage())), {"tool", "airport", "outcome", "credits"})
