"""Offline acceptance tests, using synthetic dated offers, FR24 and TfL responses."""
import json
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from starlette.testclient import TestClient
import requests
import agent_connector as c
from air import history, live
import usage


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
                landing_london="2026-12-24 04:40", fare=2000-100*i, **extra))
        for criterion in ("cost", "duration", "connections", "deadline"):
            result = c.compare_itineraries(offers, "hotel", "2026-12-24 11:00", checked_bags=True, egate=False,
                party_size=4, departure_date="2026-12-23", rank_by=criterion,
                shortlist=[r["flights"] for r in found[:6]])
            self.assertEqual(len(result["results"]), 5)
            self.assertTrue(all(r["verified"] and r["fare"] > 0 and r["duration_min"] > 0
                                and r["border_queue_min"] >= 0 for r in result["results"]))
            self.assertEqual(result["missing"], [dict(flights=found[5]["flights"], status="not found for this date")])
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
            self.assertEqual(set(result["covered_airports"]), {"LGW", "LHR"})
        self.journey.assert_not_called()
        self.status.assert_not_called()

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

    def test_health_auth_and_date_question(self):
        self.assertEqual(self.client.get("/health").text, "ok")
        self.assertEqual(self.client.post("/internal/refresh").status_code, 403)
        with patch.dict(os.environ, {"OPENSKY_LICENSED": "true", "REFRESH_TOKEN": "separate"}):
            for headers in ({}, {"Authorization": "Bearer alpha"}):
                self.assertEqual(self.client.post("/internal/refresh", headers=headers).status_code, 401)
        self.assertEqual(self.call("flight_info", {"flight_number": "BA298"})["source"], "input")
        self.assertEqual(self.call("flight_info", dict(self.args, confirmed=False))["source"], "input")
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

    def test_schema_and_connector_payload(self):
        response = self.client.post("/mcp", headers={"Accept": "application/json, text/event-stream"},
            json=dict(jsonrpc="2.0", id=3, method="tools/list"))
        tools = response.json()["result"]["tools"]
        self.assertEqual(len(tools), 7)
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
