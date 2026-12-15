import unittest
from datetime import datetime
from pathlib import Path
import sys
from unittest.mock import patch
root = Path(__file__).resolve().parent
sys.path[:0] = [str(root / "air"), str(root / "ground")]
import arrival_check as ac
import ground_plan as gp


class Immigration(unittest.TestCase):
    def test_overnight_backlog(self):
        self.assertEqual(ac.simulate_week([0, 0, 18], [1]*3, 0, 0)[0], [8, 0, 0])

    def test_lag_wraps(self):
        self.assertEqual(ac.simulate_week([0, 0, 18], [1]*3, 10, 0)[0], [0, 8, 0])

    def test_airside_bypass(self):
        self.assertAlmostEqual(ac.simulate_week([16], [1], 0, .5)[2], .8)

    def test_capacity_changes(self):
        self.assertEqual(ac.service_minutes(15, [1, 2], 0, 5), 10)

    def test_overload(self):
        for n in (10, 12):
            with self.assertRaises(ac.QueueUnavailable):
                ac.simulate_week([n], [1], 0, 0)

    def test_invalid_data(self):
        with self.assertRaises(ac.QueueUnavailable):
            ac.simulate_week([float("nan")], [1], 0, 0)

    def test_ba60_overloaded_profile(self):
        with patch.object(ac, "_week", side_effect=ac.QueueUnavailable("overload")):
            with self.assertRaises(ac.QueueUnavailable):
                gp.airside("LHR", "T5", datetime(2026,12,19,18,13), "Indian", True)

    def test_manual_override(self):
        _, steps, _ = gp.airside("LHR", "T5", datetime(2026,12,19,18,13), "Indian", True, 45)
        self.assertEqual(steps[3]["minutes"], 45)
        self.assertEqual(steps[3]["source"], "input")

    def test_ey61_with_fixture(self):
        with patch.object(ac, "_week", return_value=([65]*1008, [0]*1008, .6, [1]*1008, [0]*7)):
            ready, steps, _ = gp.airside("LHR","T4",datetime(2026,12,20,6,40),"Indian",True)
            self.assertEqual(ready.strftime("%H:%M"), "08:16")
            self.assertIn("staffed desks", steps[3]["step"])


    def test_earliest_full_hour(self):
        for hour in range(7):
            self.assertEqual(ac.staffing_share(hour, 2), .85)
        self.assertEqual(ac.staffing_share(7, 2), 1)
        self.assertEqual(ac.staffing_share(7, .3), .7)

    def test_channel_specific_peaks(self):
        def arrivals(ap, terminal, day, column):
            slots = [0] * 144
            slots[48 if column == "desk_pax" else 60] = 5000
            return slots
        with patch.object(ac, "_arrivals", side_effect=arrivals):
            ac.schedule.cache_clear()
            try:
                self.assertEqual(ac.schedule("LHR","T2",False)[1][8], 1)
                self.assertEqual(ac.schedule("LHR","T2",True)[1][8], .7)
                self.assertEqual(ac.schedule("LHR","T2",True)[1][10], 1)
            finally:
                ac.schedule.cache_clear()

    def test_0400_reset_and_late_arrivals(self):
        flights = [0] * 144
        flights[21], flights[23] = 40, 25
        residual = []
        starts, _, _ = ac.simulate_week(flights, [1]*144, 20, 0,
                                        reset_hour=4, residuals=residual)
        self.assertEqual(residual, [30])
        self.assertEqual(starts[24], 0)
        self.assertEqual(starts[26], 15)

    def test_residual_warning(self):
        fixture = ([0]*1008, [0]*1008, .6, [1]*1008, [10]+[0]*6)
        with patch.object(ac, "_week", return_value=fixture):
            with self.assertRaises(ac.QueueUnavailable):
                ac.queue_at("LGW","N","Tue",239,False)
            self.assertEqual(ac.queue_at("LGW","N","Tue",240,False)["wait_min"],0)


if __name__ == "__main__":
    unittest.main()
