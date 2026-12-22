import unittest
from datetime import datetime
from pathlib import Path
import sys
from unittest.mock import patch
root = Path(__file__).resolve().parent
sys.path[:0] = [str(root / "air"), str(root / "ground")]
import arrival_check as ac
import ground_plan as gp
from air import gulf_queue as gulf, hubs


class GulfQueues(unittest.TestCase):
    def test_terminal_parameters_and_snapshot(self):
        expected = {("DXB", "T1"): (45, 20, 20, .47), ("DXB", "T2"): (38, 10, 20, .47),
                    ("DXB", "T3"): (72, 40, 20, .47), ("DOH", "Main"): (44, 38, 20, .74),
                    ("AUH", "A"): (38, 34, 20, .54)}
        self.assertEqual(set(gulf._profiles()[0]), set(expected))
        for (airport, terminal), (desks, gates, gate_seconds, transfer) in expected.items():
            for egate in (False, True):
                with self.subTest(airport=airport, terminal=terminal, egate=egate):
                    q = gulf.estimate(airport, terminal, datetime(2026, 12, 23, 18, 17), egate)
                    self.assertEqual(q["status"], "uncalibrated")
                    # Weekly aircraft medians slightly change the AUH weights without the local event log.
                    if airport == "AUH":
                        self.assertAlmostEqual(q["transfer_share"], transfer, places=4)
                        self.assertEqual(q["mix_fallback_count"], 0)
                        self.assertAlmostEqual(q["desk_share"] + q["egate_share"], 1)
                    else:
                        self.assertEqual(q["transfer_share"], transfer)
                    self.assertEqual(q["processing_seconds"], gate_seconds if egate else 90)
                    self.assertEqual(q["lanes"], gates if egate else desks)
                    self.assertAlmostEqual(q["capacity_per_hour"],
                                           q["lanes"] * 3600 / q["processing_seconds"] * q["open_share"])
                    self.assertTrue(0 < q["weekly_load"] < 1)

    def test_both_staffing_schedules_and_transfer_discount(self):
        self.assertEqual(gulf.TIERS, (("quiet", .40, .75), ("normal", .60, .85),
                                      ("busy", .80, .95), ("peak", .95, 1.00)))
        # T2 shifts a landing at half past the hour forward by exactly 30 minutes.
        landings = [0] * gulf.SLOTS_WEEK
        for d in range(7):
            for h, volume in enumerate((30, 50, 70, 100)):
                landings[d * 144 + h * 6 + 3] = volume
        for automated, full in ((False, 1520), (True, 1800)):
            hall = gulf.HALLS["DXB"]["T2"]
            _, _, rates, load, tiers, _ = gulf._simulate(landings, hall, automated, .25)
            self.assertEqual(tuple(tiers[1:5]), gulf.TIERS)
            for h, tier in enumerate(gulf.TIERS, 1):
                self.assertAlmostEqual(rates[h * 6] * 60, full * tier[2 if automated else 1])
            self.assertAlmostEqual(load * sum(rates) * 10, sum(landings) * .50 * .75)

    def test_overnight_demand_survives_week_boundary_and_four_am(self):
        landings = [1] * gulf.SLOTS_WEEK
        # Sunday 23:20 and Monday 03:20 touch down 30 minutes before joining the queue.
        landings[-4] = landings[20] = 2000
        hall = gulf.HALLS["DXB"]["T2"]
        starts, *_ = gulf._simulate(landings, hall, False, 0)
        self.assertGreater(starts[0], 700)
        self.assertGreater(starts[24], 700)
        self.assertEqual(starts[36], 0)
        for bad in ([0] * gulf.SLOTS_WEEK, landings[:-1], [2000] * gulf.SLOTS_WEEK):
            with self.assertRaises(gulf.QueueUnavailable):
                gulf._simulate(bad, hall, False, 0)

    def test_unknown_dubai_terminal_and_assistance(self):
        args = dict(airport="DXB", landing="2026-12-23 23:45", assistance_min=20)
        estimates = [hubs.pickup(terminal=t, **args) for t in gulf.HALLS["DXB"]]
        unknown = hubs.pickup(terminal="", **args)
        self.assertEqual(unknown["pickup_local"], max(x["pickup_local"] for x in estimates))
        self.assertIsNone(unknown["terminal"])
        self.assertEqual(unknown["range_margin_min"], 30)
        self.assertEqual(estimates[2]["immigration"]["border_local"], "2026-12-24T00:45+04:00")
        self.assertTrue(unknown["immigration"]["channel_assumed"])

    def test_only_gulf_airports_use_model_and_overrides_win(self):
        with patch.object(gulf, "estimate", side_effect=AssertionError("Unexpected model call")):
            for ap in ("HKG", "SIN"):
                out = hubs.pickup(ap, "T1", "2026-12-24 12:00", egate=True)
                self.assertEqual(out["immigration"], dict(status="provisional", clearance_min=20))
            out = hubs.pickup("DOH", "Main", "2026-12-24 12:00", border_queue_min=0)
            self.assertEqual(out["immigration"], dict(status="override", clearance_min=0))
            self.assertEqual(out["pickup_local"], "2026-12-24T12:45+03:00")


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
