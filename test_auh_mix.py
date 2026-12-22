"""AUH aggregate passenger scenarios, offline and independent of the private event log."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from air import auh_mix as mix, gulf_queue as q


class PassengerMix(unittest.TestCase):
    def test_flight_origin_and_unknown_fallback(self):
        arrivals = [
            mix.Arrival(10078, "XY1", "AAAA", "ABC1", 100),
            mix.Arrival(10078, "XY2", "AAAA", "ABC2", 100),
            mix.Arrival(10078, "XY1", "BBBB", "ABC1", 100),
            mix.Arrival(10078, "XY3", "CCCC", "ABC3", 100),
        ]
        flights = {("XY1", "AAAA"): .7, ("XY2", "AAAA"): .1, ("XY1", "BBBB"): .5}
        origins = {("AAAA",): .25, ("BBBB",): .80}
        with patch.object(mix, "shares", side_effect=[flights, origins]):
            desks, gates, info = mix.queues(arrivals, 35, 10, .54)
        self.assertEqual(info["mix_fallback_count"], 1)
        self.assertAlmostEqual(desks[3], 30 + 40 + 23)
        self.assertAlmostEqual(gates[3], 90 + 10 + 23)
        self.assertAlmostEqual(info["transfer_share"], 184/400)
        self.assertAlmostEqual(sum(desks) + sum(gates), 216)

    def test_no_second_discount_or_split(self):
        desks, gates, info = q._auh_queues()
        for automated, demand in [(False, desks), (True, gates)]:
            _, net, rates, *_ = q._week("AUH", "A", automated)
            for i, count in enumerate(demand):
                self.assertAlmostEqual(net[i] + rates[i] * q.SLOT_MIN, count)
        self.assertAlmostEqual(sum(desks) + sum(gates),
                               sum(q._profiles()[0]["AUH", "A"]) * (1 - info["transfer_share"]), delta=.2)

    def test_bad_assumptions_are_rejected(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "origins.csv"
            for rows in ["AAAA,1.1", "AAAA,-0.1", "AAAA,nan", "AAAA,.2\naaaa,.8", ",.5"]:
                path.write_text("origin_icao,desk_share\n" + rows)
                with self.assertRaises(ValueError):
                    mix.shares(path, ("origin_icao",), "desk_share")

    def test_weekly_fallback_without_private_file(self):
        with patch.object(q, "_auh_events", return_value=()):
            arrivals = q._auh_arrivals.__wrapped__()
        desks, gates, info = mix.queues(arrivals, 35, 10, .54)
        self.assertEqual(info["mix_fallback_count"], 0)
        self.assertAlmostEqual(sum(desks) + sum(gates),
                               sum(r.passengers for r in arrivals) * (1 - info["transfer_share"]), delta=.2)
