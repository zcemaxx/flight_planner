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

    def test_search_scope_and_failed_calls(self):
        result = c.find_flights("Beijing", "2026-12-23", airport="LGW", via=["Dubai"], long_layover=True)
        self.assertEqual(set(result["search_plan"]), {"general-LGW", "DXB-LGW"})
        dubai = result["search_plan"]["DXB-LGW"]
        self.assertEqual(dubai["segments"][0]["arriveLocations"], [{"name": "LGW"}])
        self.assertEqual(dubai["filters"], {"transferCities": ["Dubai"]})
        record = result["search"]
        record["attempts"] = [dict(id=k, status="failed", detail="timeout") for k in result["search_plan"]]
        check = c.check_search_coverage(c.FlightSearch(**record))
        self.assertFalse(check["complete"])
        self.assertFalse(check["ready_to_compare"])
        self.assertEqual(len(check["gaps"]), 2)
        record["attempts"].append(dict(id="general-LGW", status="empty"))
        check = c.check_search_coverage(c.FlightSearch(**record))
        self.assertEqual(check["empty"], ["general-LGW"])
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
        self.assertEqual(len(tools), 9)
        form = next(t for t in tools if t["name"] == "show_traveller_form")
        uri = form["_meta"]["ui"]["resourceUri"]
        response = self.client.post("/mcp", headers={"Accept": "application/json, text/event-stream"},
            json=dict(jsonrpc="2.0", id=4, method="resources/read", params=dict(uri=uri)))
        ui = response.json()["result"]["contents"][0]
        self.assertEqual(ui["mimeType"], "text/html;profile=mcp-app")
        for text in ("ui/message", "Confirm and search", "ui/initialize", "ui/notifications/tool-result"):
            self.assertIn(text, ui["text"])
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
        args = dict(origin="Shanghai", arrive_by="2026-12-24 10:00", checked_bags=True)
        found = self.call("find_flights", args)
        plan = found["search_plan"]
        self.assertEqual(set(found["departure_dates"]), {"2026-12-23", "2026-12-24"})
        for day in found["departure_dates"]:
            for key in ("DXB-LHR", "AUH-LHR", "DOH-LGW", "direct-LGW"):
                self.assertEqual(plan[day+"/"+key]["segments"][0]["departDate"], day.replace("-", ""))
        fixed = self.call("find_flights", dict(args, date="2026-12-23"))
        self.assertEqual(fixed["departure_dates"], ["2026-12-23"])
        self.assertIn("direct-LGW", fixed["search_plan"])
        self.assertEqual(self.call("find_flights", dict(args, arrive_by="2027-01-01 10:00"))["departure_dates"],
                         ["2027-01-01", "2026-12-31"])
        search = found["search"]
        hits = {"2026-12-23/direct-LGW", "2026-12-24/direct-LGW", "2026-12-23/DOH-LHR"}
        search["attempts"] = [dict(id=k, status="results" if k in hits else "empty") for k in plan]
        search["attempts"].append(dict(id="2026-12-23/DXB-LGW", status="failed", detail="timeout"))
        wed = dict(origin="PVG", flights="CA847", airport="LGW", terminal="N", fare=400,
                   departure_local="2026-12-23 02:25", landing_london="2026-12-23 07:10")
        thu = dict(wed, departure_local="2026-12-24 02:25", landing_london="2026-12-24 07:10", fare=500)
        doh = dict(origin="PVG", flights="QR869 QR103", airport="LHR", terminal="T4", fare=450,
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
            self.assertEqual(hubs["DXB"]["searches"]["2026-12-23/DXB-LGW"], "failed")
            self.assertEqual(hubs["AUH"]["searches"]["2026-12-23/AUH-LHR"], "empty")
            cheap = self.call("compare_itineraries", dict(compare, rank_by="cost"))
            self.assertEqual(cheap["recommended_offer"]["departure_local"], wed["departure_local"])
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
        found = self.call("find_flights", dict(origin="Beijing", date="2026-12-23",
            passengers=dict(adults=1, children=1), checked_bags=True, passport="Chinese"))
        plan, search = found["search_plan"], found["search"]
        self.assertEqual(set(plan), {"general-LHR", "general-LGW", "direct-LHR", "direct-LGW",
                                     "DXB-LHR", "DXB-LGW", "AUH-LHR", "DOH-LHR", "DOH-LGW",
                                     "HKG-LHR", "SIN-LHR", "SIN-LGW"})
        self.assertNotIn("Chinese", json.dumps([plan, search]))
        for key, args in plan.items():
            self.assertEqual(args["segments"], [dict(departLocations=[{"name": "Beijing"}],
                arriveLocations=[{"name": key.split("-")[1]}], departDate="20261223")])
            self.assertEqual(args["passengers"], dict(adults=1, children=1, infants=0))
            self.assertTrue(args["filters"]["hasCheckedBaggage"])
        self.assertEqual(plan["direct-LGW"]["preferences"]["transferCount"]["filter"]["values"], [0])
        self.assertEqual(plan["DXB-LHR"]["preferences"]["transferCount"]["filter"]["values"], [1])
        self.assertEqual(plan["DXB-LHR"]["filters"]["transferCities"], ["Dubai"])
        self.assertEqual(plan["AUH-LHR"]["filters"]["transferCities"], ["Abu Dhabi"])
        search["attempts"].append(dict(id="general-LHR", status="results"))
        check = self.call("check_search_coverage", dict(search=search))
        self.assertEqual(set(check["pending"]), set(plan) - {"general-LHR"})
        self.assertFalse(check["ready_to_compare"])
        self.assertEqual(check["next_request"], plan[check["pending"][0]])
        direct = dict(origin="PEK", flights="CA937", airport="LHR", terminal="T2", fare=1100,
                      departure_local="2026-12-23 14:30", landing_london="2026-12-23 17:50")
        def connection(flights, origin, hub, depart, arrive, onward, land, fare):
            return dict(origin=origin, flights=flights, airport="LHR", terminal="T3", fare=fare,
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
        self.assertIn("DXB-LHR", blocked["coverage"]["pending"])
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
            self.assertEqual(route.call_count, 4)
        self.assertEqual(result["recommended"], "CA937")
        self.assertEqual(result["results"][0]["fare"], 1080)
        self.assertEqual(result["summary"], dict(unique_offers=4, duplicates_removed=2, eligible=1,
                         review=3, excluded=0, unavailable=0, different_date=0, meets_buffer=4))
        self.assertEqual(self.call("compare_itineraries", dict(args, party_size=1))["source"], "input")
        self.request.assert_not_called()

    def test_switch_providers_and_keep_hotel_work_separate(self):
        found = self.call("find_flights", dict(origin="Beijing", airport="LHR", date="2026-12-23",
                          via=["DXB"], providers=["Booking.com"], checked_bags=True))
        self.assertEqual(set(found["search_plan"]), {"Booking.com:general-LHR", "Booking.com:direct-LHR"})
        search = found["search"]
        search["attempts"] = [dict(id="general-LHR", provider="booking", status="results"),
                              dict(id="general-LHR", provider="Expedia", status="empty")]
        hotel = dict(destination="London", check_in="2026-12-24", check_out="2026-12-26", adults=2,
                     providers=["Booking.com", "Expedia"],
                     attempts=[dict(id="hotel", provider="Expedia", status="results")])
        review = self.call("check_search_coverage", dict(search=search, hotel=hotel))
        self.assertFalse(review["ready_to_compare"])
        self.assertEqual(set(review["pending"]), {"Booking.com:direct-LHR", "Expedia:direct-LHR",
                                                 "Expedia:DXB-LHR", "Booking.com:hotel"})
        self.assertEqual(review["gaps"][0]["status"], "unsupported")
        self.assertEqual(review["gaps"][0]["id"], "DXB-LHR")
        jobs = {(j["provider"], j["id"]): j for j in review["pending_searches"]}
        self.assertEqual(jobs["Booking.com", "hotel"]["tool"], "accommodations_search_v2")
        self.assertEqual(jobs["Booking.com", "hotel"]["criteria"]["adults"], 2)
        self.assertEqual(jobs["Booking.com", "direct-LHR"]["tool"], "flights_search")
        self.assertTrue(jobs["Booking.com", "direct-LHR"]["criteria"]["non_stop_only"])
        self.assertTrue(jobs["Booking.com", "direct-LHR"]["criteria"]["checked_bags"])
        self.assertIsNone(jobs["Expedia", "DXB-LHR"]["tool"])
        self.assertEqual(jobs["Expedia", "DXB-LHR"]["criteria"]["transfer_airport"], "DXB")
        self.assertNotIn("Trip.com", str(review))
        search["attempts"].append(dict(id="Booking.com:direct-LHR", status="empty"))
        search["attempts"].append(dict(id="*", provider="expedia.com", status="unavailable"))
        hotel["attempts"].append(dict(id="hotel", provider="Booking.com", status="empty"))
        done = self.call("check_search_coverage", dict(search=search, hotel=hotel))
        self.assertEqual(done["pending"], [])
        self.assertTrue(done["ready_to_compare"])
        self.assertFalse(done["complete"])
        self.assertIn("Expedia:general-LHR", done["empty"])
        self.assertIn("Expedia:hotel", done["completed"])
        self.assertEqual(sum(g["status"] == "unavailable" for g in done["gaps"]), 2)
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
                           via=["DXB"], providers=["Trip.com", "Booking.com"]))["search"]
        search["attempts"] = [dict(id=task, provider=p, status="results") for p in search["providers"]
                              for task in ("general-LHR", "direct-LHR")]
        search["attempts"].append(dict(id="DXB-LHR", provider="Trip.com", status="empty"))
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
