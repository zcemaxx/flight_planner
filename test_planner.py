"""Deterministic integration checks. No calls to flight or transport services."""
import unittest
from datetime import datetime
from unittest.mock import patch
import agent_connector as c
from air import opensky_profile as op
import validate_data

LAND = "2026-12-20 06:40"


def journey(start="08:34", end="09:12"):
    dep, arr = ["2026-12-20T"+t+":00" for t in (start, end)]
    return dict(startDateTime=dep, arrivalDateTime=arr, duration=38,
                legs=[dict(departureTime=dep, mode={"id":"elizabeth-line"}, duration=38,
                           instruction={"summary":"Elizabeth line"},
                           arrivalPoint={"commonName":"Tottenham Court Road"})])


class Planner(unittest.TestCase):
    def test_singapore_airlines_check_in_defaults_are_provisional(self):
        assign = op.make_terminal_lookup(*op.load_terminal_tables())
        for origin, default in (("RJAA", "T2"), ("ZSPD", "T3")):
            self.assertEqual(assign("SIN", "SIA", origin), "unknown")
            self.assertEqual(assign("SIN", "SIA", origin, allow_provisional=True), default)
        self.assertEqual(assign("SIN", "TGW", "ZSPD"), "T1")
        self.assertEqual(assign("SIN", "TNU", "WIII"), "T4")

    def setUp(self):
        self.enterContext(patch.object(c.gp, "station_origin", return_value="mock"))
        self.enterContext(patch.object(c.tfl, "journey",
            return_value={"journeys":[journey("06:00","06:38"),journey()]}))

    def test_tables(self):
        self.assertEqual(validate_data.validate()["arrivals_10min"], 6048)

    def test_airport_diversion(self):
        raw = [dict(callsign="OMA101", estDepartureAirport="OOMS", lastSeen=1797186600, icao24="0")]
        result = op.process_flights(raw, "LGW", lambda *_:"unknown", lambda *_:.7,
                                    flight_rows=op.make_flight_lookup())
        self.assertEqual(result.iloc[0].terminal, "unknown")

    def test_empty_refresh(self):
        with self.assertRaisesRegex(ValueError, "No arrivals"):
            op.build_profile(fetch=lambda *_: [])

    def test_missed_train_and_earlier_deadline(self):
        result = c.plan_trip("LHR","4", LAND, "London", "06:30", "Indian", True)
        self.assertEqual(result["options"][0]["arrive"],"09:12")
        self.assertEqual(result["options"][0]["slack_min"],-162)
        self.assertIsNone(result["latest_landing"])

    def test_deadline_buffer(self):
        r = c.plan_trip("LHR","4", LAND,"London","09:20","Indian",True,border_queue_min=20)
        self.assertFalse(r["options"][0]["meets_buffer"])
        self.assertEqual(r["latest_landing"],"05:09")
        r = c.plan_trip("LHR","4", LAND,"London","09:20","Indian",True,border_queue_min=20,buffer_min=0)
        self.assertTrue(r["options"][0]["meets_buffer"])
        self.assertEqual(r["latest_landing"],"07:43")

    def test_pickup_after_midnight(self):
        result=c.predict_pickup("LGW","South","2026-12-19 23:40","Indian",True,10,5)
        self.assertEqual(result["steps"][1]["step"], "Taxi to stand")
        self.assertEqual(result["pickup_london"],"2026-12-20T00:30+00:00")
        self.assertFalse(any("station" in s["step"] for s in result["steps"]))

    def test_no_pickup_walk(self):
        result=c.predict_pickup("LHR","T4",LAND,"Indian",True)
        self.assertIsNone(result["pickup_london"])

    def test_comparison(self):
        def option(name, fare, **kw):
            if "connection_min" in kw:
                from datetime import timedelta
                outgoing = datetime(2026,12,20,2,45)
                kw.update(hub="AUH", hub_departure_local="2026-12-20 02:45",
                          hub_arrival_local=(outgoing-timedelta(minutes=kw["connection_min"])).strftime("%Y-%m-%d %H:%M"))
            return c.Schedule(flights=name,airport="LHR",terminal="T4",fare=fare,
                departure_local=kw.pop("departure","2026-12-19 19:30"),landing_london=LAND,**kw)
        candidates=[option("Early",100,departure="2026-12-19 09:00"),
                    option("Short",200,connection_min=40,minimum_connection_min=60),
                    option("Unknown",300,connection_min=250),
                    option("Self",350,separate_tickets=True),
                    option("EY377 EY61",779,connection_min=250,minimum_connection_min=60),
                    option("More",840)]
        r=c.compare_itineraries(candidates,"London","2026-12-20 11:00","Indian",True,"USD",
                                "2026-12-19 12:00")
        self.assertEqual(r["recommended"],"EY377 EY61")
        self.assertEqual([f['status'] for f in r['results']],
                         ["eligible","eligible","review","review","excluded","excluded"])

    def test_missing_schedule_disclosed(self):
        r=c.find_flights("MLE","2026-12-20","London","11:00","Indian",True,
                         via=["Abu Dhabi"],scheduled_legs=[])
        self.assertEqual(r["flights"],[])
        self.assertIn("schedule",r["note"])

    def test_invalid_inputs(self):
        with self.assertRaises(c.ToolError):
            c.plan_trip("LGW","T4",LAND,"London")
        with self.assertRaises(c.ToolError):
            c.plan_trip("LHR","4",LAND,"London",border_queue_min=-1)

    def test_search_with_connections(self):
        r=c.find_flights("MLE","2026-12-20","London","09:20","Indian",True,via=["Doha"])
        self.assertIsNone(r["latest_that_works"])

    def test_london_dst(self):
        self.assertEqual(c.gp._dt("2026-07-01T07:00:00Z"),datetime(2026,7,1,8))

    def test_line_failure(self):
        with patch.object(c.tfl,"line_status",side_effect=c.tfl.TfLError(503,"","")):
            self.assertIn("503",c.line_status(["Elizabeth line"])["lines"][0]["status"])

    def test_complete_refresh(self):
        from datetime import timezone
        from pathlib import Path
        from tempfile import TemporaryDirectory
        # Use one scheduled sample per London terminal and synthetic records at each hub.
        rows = op.make_flight_lookup()
        def sample(icao, day):
            epoch = int(datetime(day.year,day.month,day.day,12,tzinfo=timezone.utc).timestamp())
            terminals = {"EGKK":["N","S"],"EGLL":["T2","T3","T4","T5"]}.get(icao,[])
            calls = [next(cs for cs,r in rows.items() if r["destination"]==icao and r["terminal"]==t)
                     for t in terminals] or ["ABC123"]
            return [dict(callsign=cs,estDepartureAirport="VRMM",firstSeen=epoch-3600,
                         lastSeen=epoch,icao24="123456") for cs in calls]
        with TemporaryDirectory() as folder:
            names = ['PROFILE_CSV','SLOT_CSV','FLIGHT_DAYS_CSV','HUB_ARRIVALS_CSV','HUB_DEPARTURES_CSV','META_JSON']
            files = {k:str(Path(folder)/k) for k in names}
            with patch.multiple(op,**files), patch.object(op,'load_aircraft_types',return_value={}):
                table,meta = op.build_profile(fetch=sample)
                self.assertEqual(len(table),1008)
                self.assertEqual(meta["hub_arrivals"]["flights"],len(op.HUBS))
                self.assertTrue(all(Path(p).exists() for p in files.values()))
                saved = {p:Path(p).read_bytes() for p in files.values()}
                with self.assertRaises(ValueError):
                    op.build_profile(fetch=lambda icao,d: [] if icao=="OMAA" else sample(icao,d))
                self.assertEqual(saved,{p:Path(p).read_bytes() for p in files.values()})

    def test_historical_buffer(self):
        with patch.object(c.gp,'plan',return_value={
                "airside":[], "options":[{"arrive":"10:58","slack_min":2,"legs":[]}],
                "verdict":"Tight"}):
            result=c.find_flights('MLE','2026-12-20','London','23:59','Indian',True,
                scheduled_legs=[c.tt.Leg(flight="TEST",origin="MLE",destination="LHR",
                    departure_local="2026-12-19 22:00",arrival_local=LAND,terminal="T4",source="fixture")])
            self.assertIsNone(result['latest_that_works'])
            self.assertTrue(result['flights'])

    def test_both_channels_before_seven(self):
        for ap,terminal in c.ac.DESKS:
            for eligible in (True,False):
                for hour in range(7):
                    _,shares,maximum=c.ac.schedule(ap,terminal,eligible)
                    self.assertLessEqual(shares[hour],.85)
                    self.assertGreater(maximum,0)
