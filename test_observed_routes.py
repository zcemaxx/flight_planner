"""Historical tracks use synthetic fixtures so CI needs no private data."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import agent_connector as c
from air import history


class ObservedTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        csv = Path(folder.name) / "observed_flights.csv"
        csv.write_text("""origin,destination,flight_number,takeoff_local,landing_local,arrival_day,observed_dates,source,status
PVG,HKG,XX101,19:00,21:50,0,2026-12-12,FR24_light_observed,complete
HKG,DXB,XX102,01:01,05:49,0,2026-12-13,FR24_light_observed,complete
PVG,DXB,XX103,22:00,03:00,1,2026-12-12,FR24_light_observed,complete
PVG,DXB,XX104,22:00,03:00,0,2026-12-12,FR24_light_observed,complete
PVG,DXB,XX105,22:00,03:00,1,2026-12-12,other,complete
PVG,DXB,XX106,22:00,03:00,1,2026-12-12,FR24_light_observed,partial
""", encoding="utf8")
        self.rows = list(history.tracked_rows(csv))
        self.assertEqual(len(self.rows), 3)
        mock = patch.object(history, "database", return_value=self.rows)
        mock.start()
        self.addCleanup(mock.stop)
        c.routes.route_index.cache_clear()
        self.addCleanup(c.routes.route_index.cache_clear)
        self.kw = dict(origin="Shanghai", destination_city="Dubai", airport="DXB",
                       arrival_date="2027-04-28", landing_period="morning", checked_bags=True)

    def test_midnight_and_targeted_tasks(self):
        result = c.find_flights(**self.kw)
        self.assertEqual(result["backend_requests"], 0)
        self.assertFalse(result["pricing_ready"])
        self.assertFalse(result["discovery"]["dated"]["candidates"])
        h = result["discovery"]["historical"]
        self.assertEqual(h["preferred_count"], 2)
        pair = next(x for x in h["candidates"] if x["hub"])
        self.assertEqual(pair["connection_min"], 191)
        self.assertEqual(pair["sources"], ["FR24", "FR24"])
        result = c.find_flights(**self.kw, providers=["Example Airways"], price_history=True)
        self.assertTrue(result["pricing_ready"])
        self.assertEqual(set(result["search"]["route_status"].values()), {"pending"})
        self.assertEqual(len(result["search_plan"]), 2)
        route, = result["search"]["fare_routes"]
        self.assertEqual((route["departure"], route["onward"]), ("2027-04-27", "2027-04-28"))
        comparison = c.compare_itineraries([], search=c.FlightSearch(**result["search"]))
        self.assertFalse(comparison["results"])
        self.assertEqual(comparison["historical"]["preferred_count"], 2)

    def test_unknown_departure_and_filters(self):
        self.rows[0].pop("tracked_departure")
        h = c.find_flights(**self.kw)["discovery"]["historical"]
        self.assertIsNone(next(r for r in h["candidates"] if r["hub"])["departure_local"])
        self.assertEqual(c.find_flights(**self.kw, via=["SIN"])["discovery"]["historical"]["total"], 1)
        self.assertFalse(c.find_flights(**self.kw, long_layover=True)["discovery"]["historical"]["total"])
        with self.assertRaises(c.ToolError):
            c.find_flights(**self.kw, price_history=True, providers=["Example Airways"], route_legs=[])
        self.kw["landing_period"] = "afternoon"
        with self.assertRaises(c.ToolError):
            c.find_flights(**self.kw, price_history=True, providers=["Example Airways"])
