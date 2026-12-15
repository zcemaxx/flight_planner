# Repository review

The source snapshot contains six Python files and thirteen CSVs. This update retains the MCP, Python, TfL and scheduled profile architecture.

| Original Python component | Review and changes |
|---|---|
| agent_connector.py | Seven MCP tools. Dated schedule-only flight matching, separate transfer windows with ten-minute tolerance, and explicit connection checks. |
| air/timetable.py | Normalises time zones and matches dated legs. Historical data is used after pairing for flight delay scenarios. |
| air/arrival_check.py | Applied the accepted capacity model, overnight diagnostics, queue lag, weekday rollover, separate channels and explicit unavailable results. |
| air/opensky_profile.py | Scoped terminal overrides by destination. Protected profile refresh against empty feeds and incomplete grids. Staged generated outputs before replacement. |
| ground/ground_plan.py | Added dates, buffer-aware arrival checks, missed-train filtering, station waiting and alternatives for ambiguous matches. Removed silent fallback to a 15-minute border delay. |
| ground/tfl_api.py | Serialised rate-limit reservations and made concurrent cache writes atomic. Transport errors omit request credentials. |
| test_connector.py | Made live smoke checks explicit, preventing requests on import. |

| Original CSV | Review outcome |
|---|---|
| air/arrivals_10min.csv | Removed invalid LGW/T4 series. Six terminals × seven weekdays × 144 intervals. |
| air/hourly_profile.csv | Removed corresponding invalid series. Six terminals × seven weekdays × 24 hours. |
| air/scheduled_flights.csv | New dated schedule snapshot and input format. |
| air/flight_days.csv | Preserved observed callsigns including one apparent diversion. Matches for London schedules are airport-specific. |
| air/hub_arrivals.csv | 407 of 1,168 rows lack origin. Unknown origin is excluded from origin matching. |
| air/long_haul_flights.csv | Preserved curated records. EY61 has 29% takeoff coverage in flight_days.csv, below the 75% threshold. Use actual itinerary input for this connection. |
| air/terminals.csv | One missing airline ICAO identifier. The automatic lookup skips it. |
| air/split_routes.csv | Checked route keys for duplicates. Overrides remain airport-specific. |
| air/desk_share_by_origin.csv | Retained existing proportions as assumptions. Curated flight overrides take precedence. |
| air/connecting_ratio.csv | Header only. No measured bypass data available. No automatic transfer deduction. |
| air/egate_countries.csv | Retained the table for indicative queue choice. No legal eligibility audit was performed. |
| air/seats_by_aircraft.csv | Retained zero-seat entries, including freighters. |
| air/seats_by_airline.csv | Checked airline and aircraft keys. Preserved curated layouts. |
| ground/airport_walk_times.csv | All six rows match the 20-minute lag. |

The invalid Gatwick series contained one nonzero slot with approximately 256 passengers. The source history includes OMA101 at both airports. There is insufficient evidence to allocate the invalid slot to North or South, so it was excluded. Original coverage metadata was retained with a correction note.

The scheduled job and Render account have not been changed remotely. The two new tools require supplied information. Live flight purchase, visa verification, automatic delay tracking and guaranteed connections are outside this build.
