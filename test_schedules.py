"""Offline schedule matching, including both sides of the original four-hour split."""
import unittest
from datetime import timedelta
from unittest.mock import patch
import pandas as pd
import agent_connector as c
from air import timetable as tt

FIRST = tt.Leg(flight="EY377", origin="MLE", destination="AUH", departure_local="2026-12-19 19:30",
               arrival_local="2026-12-19 22:35", source="fixture", callsign="ETD68V")
LAST = tt.Leg(flight="EY61", origin="AUH", destination="LHR", departure_local="2026-12-20 02:45",
              arrival_local="2026-12-20 06:40", terminal="T4", source="fixture", callsign="ETD5W2")


class ScheduledTests(unittest.TestCase):
    def search(self, **kwargs):
        params = dict(origin="MLE", date="2026-12-20", destination="London", arrive_by="05:00",
                      via=["Abu Dhabi"], scheduled_legs=[FIRST,LAST])
        params.update(kwargs)
        return c.find_flights(**params)

    def test_bounds(self):
        for gap in (34,35,44,45,229,230,239,240,250,251,1440,1450,1451):
            for long in (False,True):
                arrival = LAST.departure - timedelta(minutes=gap)
                first = FIRST.model_copy(update={"arrival_local":arrival.strftime("%Y-%m-%d %H:%M"),
                    "departure_local":(arrival-timedelta(hours=3)).strftime("%Y-%m-%d %H:%M")})
                actual = self.search(long_layover=long,scheduled_legs=[first,LAST])
                self.assertEqual(bool(actual["flights"]), 230<=gap<=1450 if long else 35<=gap<=250)

    def test_no_opensky_pairing(self):
        with patch.object(c.ac,"data",side_effect=AssertionError("Historical pairing")):
            for long in [False,True]:
                connection=self.search(long_layover=long)["flights"][0]["connection"]
                self.assertEqual(connection["connection_min"],250)
                self.assertTrue(connection["overlap"])

    def test_delay_cannot_change_pairing(self):
        data={("EY377","MLE","OMAA"):{"samples":4,"delay_min":35},
              ("EY61","AUH","LHR"):{"samples":5,"delay_min":40}}
        with patch.object(tt,"load_delays",return_value=data):
            row=self.search(long_layover=True)["flights"][0]
            self.assertEqual(row["connection"]["connection_min"],250)
            self.assertEqual(row["connection"]["projected_gap_min"],215)
            self.assertEqual(row["tested_landing"],"07:20")

    def test_too_little_history(self):
        with patch.object(tt,"load_delays",return_value={}):
            row=self.search()["flights"][0]
            self.assertIsNone(row["arrival_history"]["delay_min"])
            self.assertEqual(row["tested_landing"],"06:55")

    def test_median_from_actuals(self):
        archive=[]
        actuals=[]
        for i,delta in enumerate([15,25,91]):
            dt=tt.datetime(2024,1,1+i,6,40,tzinfo=tt.UTC)
            archive.append(tt.Leg(**{**LAST.model_dump(),"departure_local":f"2024-01-0{i+1} 02:45",
                                     "arrival_local":f"2024-01-0{i+1} 06:40"}))
            actuals.append(("ETD5W2","LHR",dt+timedelta(minutes=delta)))
        frame=pd.DataFrame([{"callsign":"ETD5W2","airport":"LHR"}])
        with patch.object(tt,"schedules",return_value=archive):
            tt.append_delay_stats(frame,actuals,"airport")
            self.assertEqual(frame.loc[0,"delay_median_min"],25)
            tt.append_delay_stats(frame,actuals[:2],"airport")
            self.assertEqual(frame.loc[0,"delay_median_min"],"")

    def test_airport_and_calendar_must_match(self):
        self.assertFalse(self.search(date="2026-12-21")["flights"])
        self.assertFalse(self.search(via=["Dubai"])["flights"])
        self.assertFalse(self.search(airport="LGW")["flights"])
        self.assertFalse(self.search(depart_after_local="2026-12-19 20:00")["flights"])

    def test_flight_number_normalisation(self):
        self.assertEqual(c.flight_info("EY061","2026-12-20",[LAST])["matches"][0]["flight"],"EY61")
        self.assertFalse(c.flight_info("EY061","2026-12-21",[LAST])["matches"])

    def test_unambiguous_clock(self):
        with self.assertRaises(ValueError):
            tt.local("2026-10-25 01:20","LHR")
        with self.assertRaises(ValueError):
            tt.local("2026-03-29 01:20","LHR")
        self.assertEqual(tt.minutes(tt.local("2026-10-25 01:20+01:00","LHR"),
                                    tt.local("2026-10-25 01:20+00:00","LHR")),60)

    def test_duration_alone_not_accepted(self):
        offer=c.Schedule(flights="EY377 EY61",airport="LHR",terminal="T4",departure_local=FIRST.departure_local,
                         landing_london=LAST.arrival_local, fare=779,connection_min=250)
        result=c.compare_itineraries([offer],"London","2026-12-20 11:00","Indian",True,"USD")
        self.assertEqual(result["results"][0]["status"],"review")
        self.assertIsNone(result["recommended"])
