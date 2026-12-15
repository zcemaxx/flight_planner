# Door-to-Door Arrival

London arrival planner for Heathrow T2–T5 and Gatwick North and South. A chat client calls the MCP connector. Python calculates airport timing and queries TfL. Flight matching uses dated schedules. The chat client can supply them from travel-search results. The connector makes no bookings and sends no messages.

## Updating the existing GitHub repository

The source snapshot is zcemaxx/flight_planner at commit c3b181bf44d5537f5443243c6bfd99e8e3169691. The changes archive includes complete replacement files. No earlier patches are needed.

1. Extract the changes archive. In your repository, switch to a new branch and choose **Add file → Upload files**. Drag the extracted contents, including the air and ground folders, into the repository root. Keep the original folder structure. Do not upload the ZIP or an extra enclosing directory.
2. Review the diff. Keep any newer generated profiles if your branch has advanced since the snapshot. Keep your own observations if you have already collected them. Commit on the branch, test, then merge.
3. On Render, retain the existing secrets and host setting. Install with `python -m pip install -r requirements.txt` and start with `python agent_connector.py`. Restart after a profile refresh. Check `/health`, then reconnect the client to `/mcp` so the seven tools are visible.

The full archive also contains the existing GitHub Actions workflow, .gitignore and .env.example. No local caches, credentials, or Git history are included. Check the data provider's licence before operational deployment.

## Local checks

Use Python 3.12 in a virtual environment. Run in the repository root.

```sh
python -m pip install -r requirements.txt
python validate_data.py
python -m unittest discover -v
python check_heathrow.py
python audit_capacity.py
python agent_connector.py
```

From a second terminal, `python test_connector.py` exercises the original five tools with TfL. It uses dated sample trips. Update them for a future journey if needed. The unit tests use offline fixtures.

## Tools and data flow

- `check_passport` uses a country table for indicative queue choice. Confirm eligibility, travel documents, age and biometric conditions independently.
- `flight_info` and `find_flights` accept a list of scheduled_legs or use air/scheduled_flights.csv. When supplied, the list replaces the CSV for that search. Obtain both legs from a timetable before matching. Select hubs with via. A missing schedule returns a message to supply one. At most 20 London legs are evaluated.
- `compare_itineraries` takes up to 20 supplied schedules from one origin and currency. Include baggage in each fare. Supply local departure, London arrival, London deadline and any earliest departure limit as YYYY-MM-DD HH:MM. For a connection, supply hub, hub_arrival_local and hub_departure_local. A supplied connection_min must agree with those times. Supply a verified minimum for a connection. Missing minima and self-transfers require review. The cheapest eligible trip wins, with less excess waiting breaking ties. No live airline or OTA inventory is built in.
- `plan_trip` handles a specific landing or a revised arrival. An HH:MM deadline stays on the landing day. Enter an explicit date for a next-day meeting. The latest landing uses the buffered deadline and searches back up to 24 hours from the last usable departure TfL returns. Confirm any ambiguous place match and check alternatives. Use an exact postcode if available.
- `predict_pickup` uses the same border and baggage logic. Supply exit_walk_min for customs and travel to the meeting point. Without this input, only pre-exit readiness is reported. The tool does not dispatch a driver.
- `line_status` looks up TfL service reports. Check disruption notes on the selected itinerary. Planned works and live travel times can change.

Example arguments for compare_itineraries, with illustrative times, price and a hypothetical connection minimum:

```json
{
  "itineraries": [{"flights":"EY377 EY61","airport":"LHR","terminal":"T4",
    "departure_local":"2026-12-19 19:30","landing_london":"2026-12-20 06:40",
    "hub":"AUH","hub_arrival_local":"2026-12-19 22:35","hub_departure_local":"2026-12-20 02:45",
    "fare":779,"connection_min":250,"minimum_connection_min":60}],
  "currency":"USD","depart_after_local":"2026-12-19 12:00",
  "destination":"Tottenham Court Road Underground Station",
  "arrive_by":"2026-12-20 11:00","passport":"Indian","checked_bags":true
}
```

## Schedule input

The included six legs cover three Malé to London itineraries from a previous Trip.com search for 19–20 December 2026. Verify current availability. For other routes and dates, pass scheduled_legs from a travel search or add dated rows to air/scheduled_flights.csv. The weekly job never replaces this timetable. There is no live airline feed or purchase API.

Example find_flights call using the local snapshot:

```json
{"origin":"MLE","via":["Abu Dhabi"],"date":"2026-12-20","destination":"Tottenham Court Road Underground Station","arrive_by":"11:00","passport":"Indian","checked_bags":true}
```

Each scheduled leg needs flight, origin and destination IATA codes, departure_local and arrival_local in airport time with full dates, and source. Terminal means arrival terminal and is required in London. Use YYYY-MM-DD HH:MM and include a numeric UTC offset in repeated hours. Callsign is optional for matching and needed in the archive for delay estimation. Include an explicit local departure date even for an overnight flight.

| Search | Core window | Inclusive tolerance |
|---|---|---|
| Normal | 45–240 min | 35–250 min |
| Long layover | 240–1440 min | 230–1450 min |

Both searches include 230–250 minutes. Pairing requires the same transfer airport. Only scheduled times determine elapsed connection minutes. Tight connections below 45 minutes remain visible and require review. A search match never overrides the airline minimum or confirms a city visit is feasible. Use compare_itineraries for fare ranking with airline minima and separate ticket checks.

## Delay data

The refresh job pairs OpenSky lastSeen arrival proxies with historical, dated timetable records by callsign and destination. It excludes ambiguous observations and uses a matching window from 120 minutes early to 720 minutes late. Preserve dated callsign rows covering the week being refreshed. Aggregates live in flight_days.csv and hub_arrivals.csv after refresh. There are no paired statistics in the original snapshot.

After matching, find_flights uses at least three matched arrivals for a median lateness estimate, floored at zero. This threshold is a modelling assumption. An inbound estimate can flag a tight transfer. The London stress test uses the larger of historical lateness and the requested delay margin, defaulting to 15 minutes when history is insufficient. Compare_itineraries uses its explicit delay margin. Neither tool reverse-engineers a timetable. The separate airport queue model retains its aggregate historical demand profile.

## Model and calibration

The model assumes 10 minutes to deplane and 10 to walk to the border. It shifts incoming passenger demand by the same 20 minutes. Bag unloading overlaps immigration. The model estimates additional baggage time using the landing-relative baggage readiness and a five-minute minimum. Exit and station walks are separate.

Effective desk equivalents are 19, 23, 27 and 24 for Heathrow T2 through T5. Gatwick retains 30 North and 15 South. Desk throughput is assumed to be 30 passengers per hour. The model uses historical eGate counts and three passengers per minute per gate. For each terminal and channel, mean hourly demand selects a capacity tier of 70%, 85% or 100%. The ceiling before 07:00 London time is 85%. The 04:00 reset preserves passengers still walking to the border. A residual queue suppresses automatic prediction for the affected operational day. A weekly overload also blocks predictions. Explicit what-if minutes remain available.

The default search stress test adds 15 minutes to landing. The separate 15-minute meeting buffer is required when recommending a flight. Both are configurable. A known actual landing in plan_trip needs no extra delay allowance.

The Heathrow target is at least 95% of modelled staffed passengers waiting at most 90 minutes overall. The bundled sample covers 7–13 December 2026. Peak-hour performance is reported separately. These are in-sample model checks. Physical desk counts, real queues, staffing rosters and on-time probabilities have not been measured. No new passenger transfer proportions have been fabricated.

## Maintenance

- `air/opensky_profile.py` builds five outputs for the existing weekly workflow. The source airport must match before a curated terminal can override an observed arrival. Failed downloads or incomplete airport grids stop publication. The aircraft database is optional and absent from the public repository. Refreshes without it can change the seat mix. Configure OpenSky credentials through secrets only.
- `validate_data.py` checks source CSV keys, airport grids, times and numeric ranges. It cannot verify airline schedules. `audit_capacity.py` and `check_heathrow.py` regenerate the two root-level diagnostic CSVs. Rerun after refreshing or changing assumptions. The existing weekly workflow updates source profiles only.
- To assess forecasts, copy observations.csv outside the repository. Record a frozen prediction, observed minutes from joining the queue to reaching service, and the indicated group fields. Leave unavailable predictions blank. Run `python assess_waits.py /path/to/private.csv`. Keep personal and journey records off GitHub.
