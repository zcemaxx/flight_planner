"""Offline checks only. Never call FR24 from tests."""
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from air import gulf_queue as q
from air import refresh_auh as auh


class AbuDhabiWeek(unittest.TestCase):
    def test_shift_before_binning_across_sunday_midnight(self):
        t = datetime(2026, 12, 13, 23, 28, tzinfo=auh.LOCAL)
        u = t.replace(minute=29)
        slots = q._event_slots([(t, "ETD", "B789"), (u, "ETD", "A320")],
                               {("ETD", "B789"): 300}, {"A320": 150}, 35)
        self.assertEqual(slots[0], 450 * auh.op.LOAD_FACTOR)
        self.assertEqual(sum(slots[1:]), 0)

    def test_boundary_and_missing_landing(self):
        def flight(i, t):
            return dict(fr24_id=str(i), flight='EY100', callsign='ETD100', operating_as='ETD',
                        orig_icao='LPPT', dest_icao_actual='OMAA', type='B789', flight_ended=True,
                        hex='ABC123', datetime_landed=t, datetime_takeoff=None, last_seen=t)
        a = flight(1, '2026-12-10T20:00:00Z')
        b = flight(2, '2026-12-17T20:00:00Z')
        c = flight(3, '2026-12-14T23:50:00Z')
        c['datetime_landed'] = None
        d = flight(4, '2026-12-15T22:50:00Z')
        d['dest_icao_actual'] = 'OMDB'
        sky = {('ETD100', datetime(2026,12,10,19,56,tzinfo=timezone.utc)):('ABC123','LPPT')}
        with patch.object(auh,'read',return_value=[]):
            events, missing = auh.events([b, c, d, a], sky)
        self.assertEqual([r['fr24_id'] for r in events], ['1', '3'])
        self.assertFalse(missing)
        self.assertEqual(events[1]['datetime_landed'], '')
        self.assertIn('estimate',events[1]['time_basis'])

    def test_lease_and_midnight(self):
        sample = [dict(flight_number=n, callsign='ETD3SQ', origin_icao='OPKC', typecode='A320',
                       operating_airline='GJT', arrival_local=t, datetime_landed=t,
                       metadata_inferred='', opensky_last_seen_utc='')
                  for n,t in [('EY297','2026-12-11T23:55:00+04:00'),('GW297','2026-12-12T00:05:00+04:00')]]
        hubs, legs, summary = auh.aggregate(sample, ([], [], []))
        self.assertEqual([r['flight_number'] for r in sample], ['EY297','GW297'])
        self.assertEqual(hubs[0]['typical_arrival_local'], '00:00')
        self.assertEqual(hubs[0]['days_seen'], 'Fri Sat')
        self.assertEqual(len(legs), 1)
        self.assertEqual(summary[0]['Flights per week'], 2)
        self.assertNotIn('Local departure dates', summary[0])

    def test_no_publish_while_collecting(self):
        with patch.object(auh,'pages', return_value=([{'next':'more'}], [])):
            with self.assertRaisesRegex(ValueError,'incomplete'):
                auh.refresh(None)
