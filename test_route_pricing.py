"""Regression tests for independent discovery and downstream pricing. All examples are synthetic."""
from datetime import date
import unittest

import agent_connector as c
from air.quotes import Quote, QuotePage

DAY = "2027-03-31"


def leg(number, start, end, departure, arrival):
    return c.tt.Leg(flight=number, origin=start, destination=end, departure_local=DAY + " " + departure,
                    arrival_local=DAY + " " + arrival, source="https://example.org/schedule/" + number)


DIRECT = leg("EX100", "PEK", "DXB", "07:25", "11:50")
INBOUND = leg("EX200", "PEK", "DOH", "00:05", "05:25")
ONWARD = leg("EX201", "DOH", "DXB", "06:45", "12:15")


def fixture_search(*args, **kwargs):
    """In these synthetic pricing fixtures the supplied legs are the entire timetable."""
    result = c.find_flights(*args, **kwargs)
    if kwargs.get("route_legs") and result["pending_routes"]:
        outcomes = {key: "empty" for key in result["pending_routes"]}
        return c.find_flights(*args, **kwargs, route_outcomes=outcomes)
    return result


def plan(legs=None, **kw):
    return fixture_search("Beijing", arrival_date=DAY, destination_city="Dubai", landing_period="afternoon",
                          route_legs=legs, providers=["Booking.com"], **kw)


def log_for(result, unavailable=False):
    attempts = ([dict(id="*", status="unavailable")] if unavailable else
                [dict(id=k, status="partial") for k in result["search_plan"]])
    return c.FlightSearch(**dict(result["search"], attempts=attempts))


def archived_log(**kw):
    """Old saved general results may be read, but must never initiate another search."""
    record = plan(**kw)["search"]
    record.pop("stage")
    record.pop("route_status")
    record["providers"] = ["Booking.com"]
    record["attempts"] = [dict(id=day + "/general-DXB", status="partial")
                          for day in ("2027-03-30", DAY)]
    return c.FlightSearch(**record)


def quote(**fields):
    return Quote(**dict(dict(airlines=["Example"], departure_time="07:25", arrival_time="11:50",
                             stops=0, total_price={"amount": 300, "currency": "GBP"}), **fields))


def page(*offers, day=DAY, sort="BEST"):
    return QuotePage(task="Booking.com:" + day + "/general-DXB", sort_by=sort, flight_offers=list(offers))


class OpenProviderPricing(unittest.TestCase):
    """Synthetic quotes exercise matching and comparison independently of any live site."""

    def setUp(self):
        self.legs = [INBOUND.model_copy(update={"flight": "QR893"}),
                     ONWARD.model_copy(update={"flight": "FZ2"})]
        self.sources = ["Booking.com", "Expedia", "example fares"]
        self.plan = self.make_plan(self.sources)
        self.by_provider = {v["provider"]: k for k, v in self.plan["search_plan"].items()}

    def make_plan(self, providers):
        return fixture_search("Beijing", destination_city="Dubai", arrival_date=DAY,
                              providers=providers, landing_period="afternoon", route_legs=self.legs)

    def batch(self, name, price=300, currency="GBP", **updates):
        url = None
        if name == "Booking.com":
            url = ("https://flights.booking.com/flights/?type=MULTISTOP&from=PEK.AIRPORT%7CDOH.AIRPORT"
                   "&to=DOH.AIRPORT%7CDXB.AIRPORT&multiStopDates=2027-03-31%7C2027-03-31&adults=1&sort=BEST&stops=0")
        values = dict(airlines=["Qatar Airways","Fly Dubai"], departure_time="00:05", arrival_time="12:15",
                      origin="PEK", airport="DXB", hub="DOH", total_price=dict(amount=price,currency=currency))
        return QuotePage(task=self.by_provider[name], provider=name, leg_dates=[DAY, DAY], search_url=url,
                         flight_offers=[quote(**dict(values, **updates))])

    def compare(self, *pages, log=None, supplied=None):
        return c.compare_itineraries(supplied or [], search=log or log_for(self.plan),
                                     route_legs=self.legs, quote_pages=list(pages))

    def test_open_fare_tasks_are_identical_across_sellers(self):
        for legs in ([DIRECT.model_copy(update={"arrival_local": DAY+" 12:10"})], self.legs):
            self.legs = legs
            jobs = self.make_plan(self.sources + ["Trip.com"])["search_plan"]
            by_seller = {}
            for task in jobs.values():
                self.assertIsNone(task["tool"])
                self.assertNotIn("arguments", task)
                by_seller.setdefault(task["provider"], []).append(
                    {k: v for k, v in task.items() if k != "provider"})
            self.assertEqual(len(by_seller), 4)
            self.assertTrue(all(group == by_seller["example fares"] for group in by_seller.values()))

    def test_unlisted_seller_can_price_a_journey_on_its_own(self):
        solo = self.make_plan(["example fares"])
        result = self.compare(self.batch("example fares"), log=log_for(solo))
        self.assertEqual(result["pricing"]["displayed_connections"], 1)
        self.assertNotIn("Booking.com", str(result["pricing"]))
        with self.assertRaises(ValueError):
            QuotePage(task="general-DXB", flight_offers=[quote()])

    def test_each_selected_provider_gets_the_same_dated_route(self):
        self.assertEqual(list(self.by_provider), self.sources)
        tasks = list(self.plan["search_plan"].values())
        self.assertTrue(all(t["criteria"]["routes"] == tasks[0]["criteria"]["routes"] for t in tasks))
        self.assertIsNone(tasks[2]["tool"])
        self.assertEqual(tasks[1]["sorts"], ["BEST"])
        solo = self.make_plan(["Expedia"])
        self.assertEqual(list(solo["search_plan"]), [self.by_provider["Expedia"]])
        self.assertNotIn("Booking.com", str(solo["search_plan"]))
        self.assertFalse(self.compare(self.batch("Expedia"), log=log_for(solo))["pricing"]["missing_sorts"])
        self.assertTrue(all(t["tool"] == "web_search" for t in
                            self.make_plan(["published schedules"])["search_plan"].values()))

    def test_cheapest_fare_by_source_and_equal_prices_are_not_deduplicated(self):
        pages = [self.batch(p, price) for p, price in zip(self.sources, [320, 300, 300])]
        result = self.compare(*pages, pages[-1])
        self.assertEqual(result["pricing"]["unique_summaries"], 3)
        fares = result["pricing"]["comparisons"][0]["fares"]
        self.assertEqual({q["provider"] for q in fares if q["lowest_quote"]}, {"Expedia","example fares"})
        self.assertEqual(result["results"][0]["display_fare"]["provider"], "Expedia")
        self.assertIsNone(result["recommended_offer"])

    def test_different_terms_or_currency_never_win(self):
        for page in [self.batch("Expedia", 10, "USD"), self.batch("Expedia", 30, bags_included=False),
                     self.batch("Expedia", 25, through_ticket=False)]:
            result = self.compare(self.batch("Booking.com"), page)
            fares = result["pricing"]["comparisons"][0]["fares"]
            self.assertFalse(any(q.get("lowest_quote") for q in fares))
            self.assertEqual({q["provider"] for q in fares}, set(self.sources))

    def test_provider_journey_stops_and_missing_dated_evidence(self):
        self.assertFalse(self.compare(self.batch("Expedia", hub_departure_local=DAY+" 08:30"))["pricing"]["quotes"])
        page = self.batch("Expedia", stops=1)
        self.assertFalse(self.compare(page)["pricing"]["quotes"])
        page.stop_scope = "journey"
        self.assertEqual(self.compare(page)["pricing"]["quotes"][0]["provider"], "Expedia")
        page.leg_dates = []
        with self.assertRaises(c.ToolError):
            self.compare(page)
        with self.assertRaises(ValueError):
            QuotePage(task=self.by_provider["Expedia"], provider="example fares",flight_offers=[])
        with self.assertRaises(ValueError):
            QuotePage(task=self.by_provider["Expedia"], search_url="https://expedia.com.invalid/",flight_offers=[])
        with self.assertRaises(c.ToolError):
            self.compare(self.batch("Expedia"), log=log_for(self.make_plan(["Booking.com"])))

    def test_empty_and_unavailable_providers_stay_distinct(self):
        data = self.plan["search"].copy()
        data["attempts"] = [dict(id=k, status=s) for k,s in
                            zip(self.by_provider.values(), ["partial","empty","unavailable"])]
        result = self.compare(self.batch("Booking.com"), log=c.FlightSearch(**data))
        fares = result["pricing"]["comparisons"][0]["fares"]
        self.assertEqual({q["provider"]:q.get("status") for q in fares},
                         {"Booking.com":None,"Expedia":"no_match","example fares":"unavailable"})
        self.assertFalse(any(q.get("lowest_quote") for q in fares))

    def test_provider_backend_matches_dated_task(self):
        from air.providers import normalize
        offer = c.Schedule(flights="QR893 FZ2", airport="DXB", origin="PEK", hub="DOH",
                           departure_local=DAY+" 00:05", landing_local=DAY+" 12:15",
                           hub_arrival_local=DAY+" 05:25", hub_departure_local=DAY+" 06:45",
                           connection_min=80, fare=420, fare_scope="party_total", provider="Expedia")
        criteria = self.plan["search_plan"][self.by_provider["Expedia"]]["criteria"]
        self.assertEqual(normalize(offer, "Expedia", criteria).hub,"DOH")
        result = self.compare(self.batch("Booking.com"), supplied=[offer])
        fares = result["pricing"]["comparisons"][0]["fares"]
        self.assertEqual({q["provider"]:q["amount"] for q in fares if "amount" in q},
                         {"Expedia":420,"Booking.com":300})

    def test_direct_price_is_named_without_implying_a_connection_or_exact_flight(self):
        self.legs = [leg("EK309","PEK","DXB","07:25","11:50")]
        self.plan = fixture_search("Beijing", destination_city="Dubai", arrival_date=DAY,
                                   providers=["Expedia"], route_legs=self.legs)
        key, = self.plan["search_plan"]
        page = QuotePage(task=key, leg_dates=[DAY], flight_offers=[
            quote(airlines=["Emirates"], origin="PEK", airport="DXB")])
        result = self.compare(page)
        row, = result["results"]
        self.assertEqual(row["display_fare"]["provider"], "Expedia")
        self.assertNotIn("connection_warning", row)
        self.assertIsNone(row["fare"])
        self.assertIsNone(result["recommended_offer"])


class RoutePricing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.legs = [DIRECT, ONWARD, INBOUND]
        cls.result = plan(cls.legs)
        cls.log = archived_log()

    def compare(self, *pages, **kw):
        args = dict(search=self.log, quote_pages=list(pages), route_legs=self.legs)
        return c.compare_itineraries([], **dict(args, **kw))

    def test_discovery_is_independent_of_booking(self):
        data = self.result["discovery"]
        self.assertIn("DOH", {r["hub"] for r in data["observed"]["transfers"]})
        self.assertIn("PEK", {r["origin"] for r in data["observed"]["direct"]})
        transfer, nonstop = data["dated"]["candidates"]
        self.assertEqual(transfer["connection_min"], 80)
        self.assertEqual(transfer["duration_min"], 970)
        self.assertEqual(transfer["hub"], "DOH")
        self.assertTrue(transfer["preferred"])
        self.assertFalse(nonstop["preferred"])
        self.assertTrue(all(t["tool"] == "web_search" for t in plan()["search_plan"].values()))
        self.assertEqual(len(self.result["search_plan"]), 1)
        data = self.compare(search=log_for(self.result, True))
        self.assertEqual(data["summary"]["different_date"], 0)
        self.assertEqual(data["summary"]["unique_offers"], 2)
        self.assertEqual(data["summary"]["review"], 1)
        self.assertIsNone(data["recommended_offer"])

    def test_only_database_hubs_survive_discovery_and_pricing(self):
        legs = [leg("EX300", "PEK", "IST", "00:05", "05:25"),
                leg("EX301", "IST", "DXB", "06:45", "12:15")]
        plan_data = plan(legs)
        self.assertEqual(set(plan_data["discovery"]["allowed_hubs"]), {"DOH", "HKG", "SIN"})
        self.assertEqual({r["hub"] for r in plan_data["discovery"]["observed"]["transfers"]},
                         {"DOH", "HKG", "SIN"})
        self.assertFalse(plan_data["discovery"]["dated"]["candidates"])
        self.assertFalse(plan(legs, via=["IST"])["hubs"])
        self.assertFalse(plan(legs, via=["IST"])["discovery"]["dated"]["candidates"])
        quote_page = page(quote(stops=1, hub="IST"), quote(stops=1))
        result = self.compare(quote_page, route_legs=legs)
        self.assertEqual(result["pricing"]["withheld"], 2)
        self.assertFalse(result["pricing"]["quotes"])
        self.assertNotIn("IST", result["hub_outcomes"])
        self.assertIsNone(result["recommended_offer"])

    def test_targeted_prices_group_and_match_by_carrier(self):
        feeder = INBOUND.model_copy(update={"flight": "QR893"})
        onward = ONWARD.model_copy(update={"flight": "FZ2"})
        also = feeder.model_copy(update={"flight": "CA123", "departure_local": DAY+" 00:25"})
        legs = [feeder, onward, also, DIRECT]
        data = plan(legs)
        key, = data["search_plan"]
        task = data["search_plan"][key]
        self.assertEqual(task["sorts"], ["BEST"])
        self.assertEqual(task["optional_sorts"], ["CHEAPEST", "FASTEST"])
        self.assertEqual([s["arrival"]["iata_code"] for s in task["criteria"]["routes"]], ["DOH", "DXB"])
        self.assertTrue(task["criteria"]["non_stop_only"])
        log = log_for(data)
        self.assertFalse(log.coverage()["pending"])
        url = ("https://flights.booking.com/flights/?type=MULTISTOP&from=PEK.AIRPORT%7CDOH.AIRPORT"
               "&to=DOH.AIRPORT%7CDXB.AIRPORT&multiStopDates=2027-03-31%7C2027-03-31"
               "&adults=1&sort=BEST&stops=0")
        q = quote(airlines=["Qatar Airways", "Fly Dubai"], departure_time="00:05",
                  arrival_time="12:15", route_label="PEK - DOH - DXB")
        def check(*items, link=url):
            batch = QuotePage(task=key, search_url=link, flight_offers=list(items))
            return self.compare(batch, search=log, route_legs=legs)

        other = q.model_copy(update={"airlines":["Air China", "Fly Dubai"], "departure_time":"00:25"})
        result = check(q, q, other)
        self.assertEqual(result["pricing"]["displayed_connections"], 2)
        self.assertEqual(result["pricing"]["matched_fares"], 0)
        self.assertEqual(result["pricing"]["unique_summaries"], 2)
        self.assertNotIn(key, result["pricing"]["missing_sorts"])
        self.assertIsNone(result["recommended_offer"])
        for row in result["results"]:
            if row["hub"]:
                self.assertEqual(row["display_fare"]["amount"], 300)
                self.assertIn("re-check", row["connection_warning"])
                self.assertIsNone(row["fare"])
                self.assertEqual(row["status"], "review")
        for bad in (dict(stops=1), dict(airlines=["Unknown", "Fly Dubai"]),
                    dict(airlines=["Fly Dubai", "Qatar Airways"]),
                    dict(airlines=["Air China","Fly Dubai"]), dict(route_label="PEK - IST - DXB"),
                    dict(arrival_date=date(2027,4,1)), dict(flights=["QR1","FZ2"])):
            self.assertFalse(check(q.model_copy(update=bad))["pricing"]["quotes"])
        for link in (url.replace("DOH", "SIN"), url.replace(DAY,"2027-03-30"), None):
            with self.assertRaises(c.ToolError):
                check(q, link=link)
        ambiguous = feeder.model_copy(update={"flight":"QR999"})
        legs.append(ambiguous)
        self.assertFalse(check(q)["pricing"]["quotes"])

    def test_multicity_uses_hub_departure_day_and_retry(self):
        feeder = leg("QR101","PEK","DOH","17:00","23:05").model_copy(update={
            "departure_local":"2027-03-30 17:00", "arrival_local":"2027-03-30 23:05"})
        next_day = leg("FZ201","DOH","DXB","00:50","03:05")
        plan_data = fixture_search("Beijing",destination_city="Dubai",arrival_date=DAY,
                                   providers=["Booking.com"],route_legs=[feeder,next_day])
        key, = plan_data["search_plan"]
        log = c.FlightSearch(**dict(plan_data["search"], attempts=[dict(id=key,status="failed")]))
        retry, = log.coverage()["retry_searches"]
        self.assertEqual([r["flight_date"] for r in retry["criteria"]["routes"]], ["2027-03-30",DAY])

    def test_published_search_scope(self):
        data = fixture_search("Beijing", arrival_date=DAY, destination_city="Dubai")
        for task in data["search_plan"].values():
            self.assertEqual(task["criteria"]["allowed_hubs"], ["DOH", "HKG", "SIN"])
            self.assertNotIn("through flights", task["query"])
            self.assertNotIn("IST", task["query"])

    def test_all_valid_combinations_and_no_short_or_cross_airport_transfer(self):
        early = leg("EX300", "PEK", "DOH", "00:20", "05:40")
        tight = leg("EX301", "PEK", "DOH", "00:35", "06:30")
        other = leg("EX302", "PEK", "SAW", "00:35", "05:40")
        data = plan([early, other, tight, *self.legs])["discovery"]["dated"]["candidates"]
        self.assertEqual({r["flights"] for r in data}, {"EX100", "EX200 EX201", "EX300 EX201"})
        self.assertEqual(len(plan(self.legs, via=["HKG"])["discovery"]["dated"]["candidates"]), 1)

    def test_midnight_and_local_dates(self):
        earlier = INBOUND.model_copy(update={"departure_local": "2027-03-30 00:05",
                                             "arrival_local": "2027-03-30 05:25"})
        rows = plan([earlier, ONWARD])["discovery"]["dated"]["candidates"]
        self.assertFalse(rows)
        q = quote(stops=1, hub="DOH", departure_time="00:05", arrival_time="12:15")
        answer = self.compare(page(q, day="2027-03-30"), page(q))
        first, second = answer["pricing"]["quotes"]
        self.assertEqual(first["candidate"], "EX200 EX201")
        self.assertEqual(first["match"], "possible")
        self.assertIsNone(second["candidate"])
        self.assertEqual([t["elapsed_min"] for t in second["time_scenarios"]], [970, 2410])
        self.assertIsNone(answer["recommended_offer"])
        self.assertTrue(next(r for r in answer["results"] if r["hub"])["midnight_reminder"])

    def test_no_fare_from_clocks_or_ambiguous_results(self):
        q = quote(origin="PEK", airport="DXB", arrival_date=date.fromisoformat(DAY), carrier_codes=["EX"])
        result = self.compare(page(q), page(q, sort="CHEAPEST"), page(q, sort="FASTEST"))
        prices = result["pricing"]
        self.assertEqual(prices["unique_summaries"], 1)
        self.assertEqual(prices["quotes"][0]["occurrences"], 3)
        self.assertEqual(prices["quotes"][0]["match"], "high_confidence")
        self.assertEqual(prices["matched_fares"], 0)
        self.assertNotIn("Booking.com:2027-03-31/general-DXB", prices["missing_sorts"])
        other = DIRECT.model_copy(update={"flight":"EX101"})
        ambiguous = self.compare(page(q), route_legs=[DIRECT, other])
        self.assertIsNone(ambiguous["pricing"]["quotes"][0]["candidate"])

    def test_exact_requires_full_route_and_currency(self):
        q = quote(origin="PEK", airport="DXB", arrival_date=DAY, flights=["EX100"])
        self.assertEqual(self.compare(page(q))["recommended_offer"]["fare"], 300)
        self.assertIsNone(self.compare(page(q), currency="JPY")["recommended_offer"])
        wrong = q.model_copy(update={"arrival_date":date(2027, 4, 1)})
        self.assertEqual(self.compare(page(wrong))["pricing"]["matched_fares"], 0)
        with_bags = archived_log(checked_bags=True)
        self.assertIsNone(self.compare(page(q), search=with_bags, checked_bags=True)["recommended_offer"])

    def test_connection_needs_protected_ticket_and_minimum(self):
        q = quote(origin="PEK", airport="DXB", arrival_date=DAY, hub="DOH", flights=["EX200","EX201"],
                  departure_time="00:05", arrival_time="12:15", stops=1)
        self.assertIsNone(self.compare(page(q))["recommended_offer"])
        short = q.model_copy(update={"through_ticket":True, "minimum_connection_min":95})
        self.assertIsNone(self.compare(page(short))["recommended_offer"])
        valid = short.model_copy(update={"minimum_connection_min":60})
        self.assertEqual(self.compare(page(valid))["recommended_offer"]["hub"], "DOH")

    def test_wrong_airline_cannot_match_an_identical_clock(self):
        result = self.compare(page(quote(airlines=["Qatar Airways"])),
                              route_legs=[DIRECT.model_copy(update={"flight":"EK309"})])
        self.assertEqual(result["pricing"]["quotes"][0]["match"], "unmatched")

    def test_invalid_quote_scope_or_source(self):
        with self.assertRaises(c.ToolError):
            self.compare(page(quote(), day="2027-04-01"))
        with self.assertRaises(c.ToolError):
            self.compare(page(quote(origin="PVG")))
        with self.assertRaises(c.ToolError):
            wrong_day = page(quote()).model_copy(update={
                "search_url": "https://flights.booking.com/flights/?depart=2027-03-30"})
            self.compare(wrong_day)
        with self.assertRaises(ValueError):
            QuotePage(task="Booking.com:general-DXB", search_url="https://flights.booking.com.invalid/", flight_offers=[])
        with self.assertRaises(c.ToolError):
            plan([DIRECT.model_copy(update={"source":"historical observation"})])

    def test_only_partial_data_keeps_routes_separate(self):
        answer = self.compare(page(quote()), route_legs=[])
        self.assertEqual(answer["results"], [])
        self.assertEqual(answer["pricing"]["unique_summaries"], 1)
        self.assertEqual(len(answer["planning_leads"]), 5)
        self.assertIsNone(answer["recommended_offer"])
