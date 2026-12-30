"""Only complete, dated, priced rows reach the final widget."""
import unittest
from air.quotes import passenger_results


class PassengerResults(unittest.TestCase):
    def setUp(self):
        self.row = dict(origin="PVG", airport="DXB", flights="EX101", verified=True,
                        departure_local="2027-04-28 00:05", landing_local="2027-04-28 05:25",
                        duration_min=560, status="eligible", schedule_sources=["https://example.org/schedule"])
        self.quote = dict(schedule=dict(flights="EX101", departure_local=self.row["departure_local"],
                                        landing_local=self.row["landing_local"]),
                          provider="Agency", search_url="https://example.org/search", match="possible",
                          airlines=["Example"], total_price=dict(amount=123, currency="SGD"))

    def display(self, rows, quotes, coverage=None):
        return passenger_results(rows, dict(quotes=quotes), coverage, "SGD", "cost", None)

    def test_price_and_schedule_both_required(self):
        self.assertFalse(self.display([self.row], []))
        self.assertFalse(self.display([], [self.quote]))
        self.assertFalse(self.display([self.row], [self.quote], dict(pending=["direct"])))
        for changes in [dict(status="excluded"), dict(verified=False), dict(landing_preference_match=False),
                        dict(schedule_sources=[]), dict(hub="HKG"), dict(departure_local="2027-04-27 00:05")]:
            self.assertFalse(self.display([dict(self.row, **changes)], [self.quote]))
        for changes in [dict(arrival_date="2027-04-27"), dict(search_url=None),
                        dict(total_price=dict(amount=0,currency="SGD"))]:
            self.assertFalse(self.display([self.row], [dict(self.quote, **changes)]))
        result, = self.display([self.row], [self.quote])
        self.assertEqual(result["display_fare"]["amount"], 123)

    def test_whole_trip_offer_requires_named_seller_and_link(self):
        row = dict(self.row, schedule_sources=[], fare=123, fare_scope="party_total",
                   provider="Agency", source_url="https://example.org/ticket")
        self.assertTrue(self.display([row], []))
        for changes in [dict(fare_scope="unknown"), dict(source_url=None), dict(provider=None)]:
            self.assertFalse(self.display([dict(row, **changes)], []))
