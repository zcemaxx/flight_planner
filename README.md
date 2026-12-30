# Triplanner

Triplanner is a public MCP service for flight comparisons and chauffeur pickup estimates at LHR, LGW, DXB, DOH, AUH, HKG and SIN. ChatGPT can use [the skill](triplanner/skills/triplanner/SKILL.md) in a separately packaged plugin. The Python service supplies three interactive widgets, calculations, airport data and provider integrations. No OpenAI API key, separate account or booking operation is involved.

## Connect on ChatGPT web

In [Plugins](https://chatgpt.com/plugins), choose **+ → Add custom MCP server**. Use **Triplanner** as the name, **https://flight-planner-pf5y.onrender.com/mcp** as the server URL and **No authentication**. Review the permissions before creating the connection. This registers the tools and server instructions. The separate ZIP also contains the detailed conversation skill. See [OpenAI's connection guide](https://developers.openai.com/api/docs/guides/custom-mcp-server).

Anyone with the URL can discover all ten tools, open the traveller form, check passport queues, search history, check search coverage, compare supplied flights, plan journeys, predict pickups, compare hotel arrival against verified hours, check TfL and look up supplied tickets. Confirmed-flight status already in the shared 15-minute cache is labelled with its source and possible age. A cache miss can only spend credits on an authorised connection. The public ChatGPT connection cannot start a paid lookup. When live status is unavailable, provide a dated landing from the ticket or a passenger update for a clearly labelled scenario.

## Arrival-first planning

[Try the traveller form](ui/traveller.html) and [explore sample results](ui/results.html) in a browser. The standalone examples use synthetic data and send nothing. In ChatGPT, call `show_traveller_form` once and wait for its submission. It confirms the search and priority. Ask missing essentials in text only if the host lacks widget support. Refresh the custom MCP connection after deploying changes.

For an arrival deadline, omit `date` and send a dated `arrive_by` in the arrival city’s time zone. Triplanner checks flights departing on the deadline date and the preceding date in the origin’s local calendar. Keep the date prefix on every search ID, for example `2026-12-24/direct-LGW`. Never carry over an offer from a different date. An explicit departure date restricts the search to that day. A two-day window is a starting point and may miss longer itineraries.

### Plan a trip

Use `origin` and `destination_city` for cities. Choose an arrival date or an origin departure date, with optional flexibility of one day either side. An arrival date checks departures on that date and the preceding day for each allowed arrival. The landing date is checked again at destination. No deadline, postcode or hotel is needed. Preferred landing period takes priority over the chosen sort. The optional budget is GBP per traveller. For group fares with an unknown basis, check the fare before applying the budget.

The first five eligible flights have a `border_alert` for the scheduled landing, after taxi, deplaning and walking. **Long queue** starts at 60 minutes. **Peak time** uses the highest staffing band in the historical model, even with shorter waits. **Possible long queue** means unknown terminals fall on both sides of the threshold. Missing profiles are labelled unavailable. Selecting shortest queue compares the longest projected wait for each eligible offer and sorts unknowns last. Warnings never remove flights. The lane defaults to staffed desks when unspecified. HKG and SIN have no wait forecasts.

### Door-to-door

Use an address or hotel with a known flight. Choose an ETA or set a dated destination deadline. London also supports shopping with onward public transport via TfL. For a car or taxi at any covered airport, the host obtains a sourced transfer duration to the exact address. The server combines it with the pickup range and checks the later estimate against any deadline and buffer. No road time is generated when a route cannot be verified.

### Airport exit & pickup

Enter a known inbound flight and local arrival date. Use the dated landing from the ticket when available. Cached status or an authorised lookup can supply the landing for a confirmed flight. Reuse the traveller's bags, lane, assistance and meeting walk. The exit window ends in the arrivals hall. Pickup includes the additional walk to the meeting point. Drafts are editable and never sent.

### Check hotel arrival

Select **Check hotel arrival** on the door or pickup card. The only inputs are hotel and transport. ChatGPT runs the lookup using supplied reservation terms, a known Booking.com property via `accommodations_details`, or the exact hotel's official site via web search. The host must have access to one of these sources. The MCP service extracts check-in fields from `booking_details` or accepts a sourced `policy`. It does not fetch arbitrary URLs. A direct MCP client must perform the requested lookup itself. A property policy check does not search room availability.

Compare estimated arrival **at reception** with published check-in hours on the reserved night. Early arrivals get early check-in and luggage storage drafts. The normal case needs no message. Late arrivals get a request for key collection instructions. For a missing or conflicting policy pass `lookup_complete=true` without hours. The result offers an enquiry. A 24-hour reception alone does not establish unrestricted check-in.

The demo lists six London arrival airports. Heathrow (LHR) and Gatwick (LGW) are selected by default. Stansted, Luton, London City and Southend are disabled and labelled **Coming soon**. Dubai International, Doha, Abu Dhabi, Hong Kong and Singapore can each be selected as a destination. Dubai World Central and other destinations remain preview-only. Pass one selected airport to `find_flights` or omit `airport` for the selected city's supported arrivals. `compare_itineraries` reports unsupported arrivals separately in `skipped_airports` for London searches. Departure and transfer airports remain unrestricted.

## Estimated chauffeur pickup

For DXB, DOH, AUH, HKG and SIN, call `predict_pickup` with the airport, local landing date and time, terminal when known and checked bags. The response provides `pickup_local`, `be_there`, `range_local`, timestamped steps and explicit assumptions. Confirm the actual terminal and meeting point before travel. Flight comparison applies the requested delay allowance first. For a known landing use the actual touchdown directly. No paid lookup is needed for this calculation.

[The planning assumptions](air/hubs.py) allow 10 minutes to taxi, 10 to deplane, 10–20 to walk to the border and 10 for customs and walking to the driver. Checked baggage is expected 45 minutes after touchdown, with five minutes minimum for retrieval. The pickup window is ±20 minutes, widened to ±30 when the terminal is unknown. For an unknown DXB terminal we take the latest estimated clearance across the three halls. HKG and SIN retain a provisional 20-minute passport control allowance. In all five hubs, an explicit `border_queue_min` overrides the entire passport control step, including processing.

### Gulf immigration estimates

DXB, DOH and AUH use [a ten-minute weekly simulation](air/gulf_queue.py). Choose `egate=true` only when the traveller confirms use of the local automated channel. A missing choice uses staffed desks. No eligibility is inferred from nationality. The form carries this preference through comparison without sending it to flight providers. A manual pickup prediction can use the same choice.

The uncalibrated `immigration` output separates waiting time from service seconds. The whole-minute clearance allowance rounds their sum up. A predicted empty queue still requires processing. Flight comparisons use the delayed landing scenario. Assistance and walking overrides change when that traveller joins the queue. No live wait, belt or staffing data is available.

| Hall | Staffed desks | eGates | Seconds per desk / gate | Equipment evidence |
|---|---:|---:|---|---|
| Dubai T1 | 45 | 20 | 90 / 20 | [Airport operator](https://media.dubaiairports.ae/terminal-1/). [Engineering figures](https://daep.gov.ae/our-airports/dubai-international-dxb/terminal-1/) differ. |
| Dubai T2 | 38 | 10 | 90 / 20 | [Airport operator](https://media.dubaiairports.ae/terminal-2/) |
| Dubai T3 | 72 | 40 | 90 / 20 | [Airport operator](https://media.dubaiairports.ae/terminal-3/) |
| Doha Main | 44 | 38 | 90 / 20 | [Historical desk count](https://portal.moi.gov.qa/UNCCPCJDoha/English/Hamad_Airport.html). Assumes half the [76 gates in both directions](https://www.gulf-times.com/pdf/2026/06/17/main-20260617-1.pdf?ts=012943#page=12) serve arrivals. |
| Abu Dhabi A | 38 | 34 | 90 / 20 | [Terminal A opening report](https://www.cntravellerme.com/story/abu-dhabi-airports-new-terminal-a). Arrival allocation unverified. |

Weekly profiles allocate reported landings across observed weekdays at the typical local time. AUH uses individual FR24 and OpenSky arrival times and aircraft when the matching private event log is available. Assign the recorded arrival terminal or use route and airline defaults, and exclude known domestic movements, cargo and private aircraft. Count each observation once. Use airline seats, aircraft-type seats or 150 seats in that order at 90% occupancy. Rare flights, missing observations, an unassigned Dubai terminal or actual flight bunching can make queues longer than predicted.

[OAG’s 2025 traffic shares](https://www.oag.com/hubfs/OAG%20webinar%20-SE%20Asia%20Mar26.pdf#page=7) approximate airside bypass at 47% for Dubai, 74% for Doha and 54% for Abu Dhabi. These are airport-wide proxies from [connecting_ratio.csv](air/connecting_ratio.csv). Dubai and Doha split remaining demand evenly between channels.

**AUH passenger mix for 11–17 December 2026** uses two editable scenario tables. Neither source provides passenger itineraries or origin-level channel counts.

- [Flight transfers](air/auh_flight_transfers.csv) uses the profile flight number and origin ICAO. Multiply passengers by `1 - connect_share` to estimate border entrants. A missing service uses the airport proxy. The initial Etihad network assumption uses [OAG’s historical carrier comparison](https://www.oag.com/hubfs/free-reports/2025-reports/Middle-East-2025.pdf#page=10) at 77%. Air Arabia Abu Dhabi at 25% and other carriers at 10% are exploratory assumptions. For each arrival, count observed departures 60–240 minutes later, excluding unknown destinations, domestic flights and returns to the origin country. Weight the same network by 1 and others by 0.1. Coverage of outbound flights is incomplete. The service’s mean score s scales initial odds by `0.75 + 0.5 × s / (s + 10)`. A common multiplier then fits the dated sample to 54% transfers by passenger volume. Actual operators determine seat capacity, even for wet leases.
- [Origin channels](air/auh_origin_channels.csv) uses the origin airport ICAO. Multiply border entrants by `desk_share` and send the remainder to Smart Gates. To explore repeat travel, assume 55% staffed below seven arrivals per week, 50% at 7–20 and 45% from 21. Unknown origins use 50%. Frequency is an unverified proxy. Keep the traveller’s confirmed channel independent of this population model.
- Reported shares are weighted weekly averages. The fallback using typical aircraft can change the weights slightly. For a new dated sample, run `python -m air.auh_mix` from the project root. Existing files are preserved and new results use `.candidate.csv`. Review before replacing any calibrated inputs. Direct edits apply after restart without automatic rescaling. Run `python validate_data.py` to check keys and limits.

Staffing follows typical hourly border arrivals relative to the terminal’s busiest hour. Up to 40%, 60%, 80% and above 80% of peak demand respectively use 40/60/80/95% of desks and 75/85/95/100% of eGates. Backlogs roll into the following day and week. Missing weekdays or unsustainable demand suppress the affected estimate. Explicit overrides remain available. Restart after changing the bundled tables to rebuild the cached profiles.

The default `arrival_day` ranking favours eligible arrivals at the selected endpoint on the requested day. Earlier arrivals remain alternatives. Departures before 05:00 carry a previous-evening reminder and exact ticket date. `compare_itineraries` supplies the results widget with the complete ranked list and every in-scope hub, including review, excluded, empty and failed outcomes.

## Flight and hotel searches across providers

### Route discovery and pricing in v1.9.7

Store the private FR24 export as `air/private_history/observed_flights.csv` or point `TRIPLANNER_FR24_HISTORY` at a private CSV file and restart. On Render use the secret file `triplanner-fr24.csv` under /etc/secrets. The explicit path takes priority. Keep raw data out of Git. Only complete FR24_light_observed rows with valid airports, flight numbers, dates and clocks are used. With no export the server uses the existing local archive. Inspect `discovery.historical.fr24_records` to check the loaded count. No paid lookup runs.

The first call returns historical estimates per route. Recorded runway times are approximate, possibly from different seasons or weekdays. A missing departure clock gives possible search dates within the preceding 24 hours. Check actual departures and any earliest-departure constraint with sellers. The table shows up to 60 estimates across hubs. If preferred estimates exist, call `find_flights` again with `price_history=true` and selected providers, omitting dated legs and outcomes. This builds targeted direct and two-leg tasks for all matching date combinations. Timetable checks stay pending. Historical rows never count as verified schedules or priced offers.

The submitted form shows an expandable snapshot of departure dates for every direct and connecting route. Each subsequent `find_flights` response can display a new timetable card. `compare_itineraries` displays partial results before pricing finishes and inherits omitted baggage, party size and layover settings from the original search. Explicit conflicts are rejected. These cards show snapshots as calls complete. There is no background verification job.

After deploying, refresh tools for the existing app-backed connection. Confirm that `find_flights` exposes `price_history`, `route_legs` and `route_outcomes`, and that `compare_itineraries` exposes `route_legs` and `quote_pages`. Older clients may pass `scheduled_legs` for date-only searches without a deadline. Deadline-based legacy planning retains its existing meaning.

On confirmation the traveller form sends `tools/call` for `find_flights` through the MCP Apps host. It waits for a discovery result before sending the criteria, dates, airports, allowed hubs, historical flight numbers and timetable task IDs to chat. An unsupported bridge, rejected call or invalid result stops the automatic handoff and offers a manual retry. Known flights skip discovery. For text requests without a discovery summary, call `find_flights` before shopping. The observed route map joins archived sectors by IATA airport and includes route-only leads without reliable clocks. Only destination-specific hubs from the historical shortlist are allowed. A via preference can narrow this set. The host checks dated timetables only for direct flights and those listed hubs, then passes `route_legs` with source URLs to `find_flights`. The server combines direct and one-stop flights backwards from the destination across the requested departure dates. It uses UTC elapsed minutes, local arrival dates and the existing connection windows. The schedule is only as complete as the available sources. No automatic worldwide schedule feed is included.

Each `pending_routes` ID covers a departure date, arrival airport and direct or connecting route. A dated itinerary verifies that ID. For investigated IDs without a candidate, report `route_outcomes` with `empty` for no match, `unavailable` for missing timetables or `failed` for a verification error. Leave unexamined IDs pending. Resubmit cumulative legs and outcomes. In the dated fallback, pricing waits for every required ID. The host supplies negative outcomes and the server cannot independently confirm them. The Connections tab includes unpriced schedules and routes requiring review.

After discovery, rerun `find_flights` with the verified `route_legs` and the selected provider names. Each commercial provider receives the same preferred routes grouped by origin, transfer, destination and both local departure dates. The host maps each task to the provider's multi-city search or checks both legs in one complete itinerary on its public results page. The server does not call arbitrary URLs. A provider name alone does not give access to its inventory. ChatGPT can choose accessible online travel agencies or airlines when the traveller has no preference. All fare tasks use the same criteria. The host maps each to a real tool or public page and reports default results as `BEST`. Extra sorts are optional. Known provider names retain link validation. Saved general fare reports can be read without scheduling more general searches.

Return the search log and `quote_pages` to `compare_itineraries`. Scope each page to its provider and full task key. For multi-city offers supply both local `leg_dates`, the original route label or three airport codes, and a total for the party. Use `stop_scope=legs` for zero extra stops or `journey` for a single through connection. Never add separate tickets. `pricing.comparisons` preserves each seller's amounts, missing results and search links. The table marks the lowest comparable quote only across providers with matching currency and ticket and luggage terms. Quotes with incomplete ticket evidence stay separate from budget checks and recommendations. No live provider credentials or subscriptions are included.

### Server adapters and historical alternatives

The [adapter interface](air/providers.py) accepts through itineraries from trusted server integrations. No external shopping account is enabled. The adapters in [the offline tests](test_provider_planning.py) use fictional data. Keep production credentials on the server. Before adding a paid integration, enforce authorisation and a daily provider allowance before each billable request. The 24-call ceiling per search includes one retry per failed hub query. It does not protect account balances across requests.

An adapter takes the requested departure day, route, party, baggage and stop criteria. Return a GBP batch with origin, flight numbers and airport-local dated times. Include both hub times for a connection. Mark truncated results partial. Enforce transport timeouts in each adapter. Preserve the search log and combine `backend_offers` with the results of any remaining host searches in one currency before calling `compare_itineraries`.

Keep up to five unverified route leads separate from dated offers. The sampled landing counts and weekdays describe the recorded UTC window only. Typical hub times can rule out implausible historical pairings. A plausible gap does not confirm a through ticket. A rejected historical pairing never cancels a targeted live query. Use `rank_by=door_arrival` with a London address and deadline to prefer eligible arrivals on the requested day with the most time to spare.

### Optional website counts

Disabled by default. Review the website notice, hosting logs and retention before enabling. The site requires `enableCounts` in demo.js and the service requires `TRIPLANNER_SITE_COUNTS=1`. With both enabled a visitor can opt in for the current page. Inspect the `site:` rows with `python usage.py`. They are UTC event totals, not unique visitors. A public endpoint can receive synthetic events. Storage follows the existing usage database lifetime.

### Host workflow

ChatGPT runs selected travel plugins in the same conversation. Triplanner checks the outcomes ChatGPT reports. It cannot observe calls to other plugins, install a connector or book a trip. Selecting a provider by name does not establish that the plugin is available.

1. Reuse the form's discovery summary or call `find_flights` alone with the traveller's criteria if it is missing. During `discovery`, the server supplies timetable checks only, even when sellers were specified. Verify dated routes and call again with `route_legs` and the selected providers. Only `stage=pricing` enables commercial searches, including server adapters. The default adapter registry is empty. If no dated route qualifies or no seller is available, show alternatives or historical leads without prices. Use the latest log for coverage. Older reports can still be compared without generating new general fare requests.
2. After each provider search, append an entry such as `{"provider":"example fares","id":"direct-LHR","status":"results"}` to `search.attempts`. Newly used providers join the plan automatically. Each retry updates only that provider and query. Report successful zero results as `empty`, errors as `failed`, missing filters as `unsupported` and incomplete coverage as `partial`. Include a short `detail` for problems. Use `{"provider":"example fares","id":"*","status":"unavailable"}` if the host cannot access that seller.
3. Call `check_search_coverage` with the flight `search` and/or an explicitly requested `hotel` stay. For example, a hotel log can be `{"destination":"London","check_in":"2027-05-02","check_out":"2027-05-04","adults":2,"rooms":1,"providers":["Booking.com","Expedia"],"attempts":[]}`. Use `id: "hotel"` for hotel outcomes. Start a new log when criteria change. Hotel and flight calls are tracked independently.
4. Run `pending_searches` and `retry_searches` and recheck. The host retries a failed targeted hub once. Map `criteria` into the selected seller's own fields. For flight pricing `tool` is null so the host can choose an available native search or public page. Disclose missing tools. Never substitute another provider's results.
5. Pass the flight `search` and every supported dated offer to `compare_itineraries`. Each reported hit needs a matching offer from that provider. Use `fare_scope` to distinguish `party_total`, `per_person` and `unknown`. Only confirmed group totals can earn a cheapest label for families. Address-free comparisons support up to 250 unique offers per search day. Door routing accepts 42 per search day or 20 in a standalone comparison. Coverage describes reported searches and cannot establish market-wide availability.

## Try it locally

Use Python 3.12. From a virtual environment in this checkout run

```sh
python -m pip install -r requirements.txt PyYAML
python validate_data.py
python -m unittest discover -v
python package_plugin.py
```

Run `python test_widgets.py` and open the printed loopback URL to try all three widgets with synthetic data in a local MCP Apps test host. Requests appear on the page and stay local.

The tests run offline. Fixtures include five dated party fares, a Thursday meeting, missed connections, scheduled rechecks, disruptions, daylight saving changes, public discovery and FR24 authorisation, failures and limits. See [acceptance checks](ACCEPTANCE.md). The packager validates the manifests, skill, icons and ZIP contents. Only the five files in [triplanner/](triplanner/) go into `dist/triplanner.zip`. The [OpenAI plugin format](https://developers.openai.com/plugins/build/plugins) binds the skill to the public Streamable HTTP endpoint.

Run `python agent_connector.py` locally without a token. The MCP address is http://127.0.0.1:8000/mcp. In a second terminal run `python test_connector.py` for a public smoke check, including a TfL status request. It skips FR24. Never put a token in chat, a URL, tool arguments, source control or the plugin archive.

## Render rollout

Use the existing GitHub-linked service. The [Render Blueprint](render.yaml) documents a single-instance deployment with persistent storage. Review its paid plan and disk settings before applying. Do not create a duplicate service. Use [Render's Blueprint reference](https://render.com/docs/blueprint-spec) for the equivalent dashboard fields.

1. Configure the existing service to build with `python -m pip install -r requirements.txt`, start with `python agent_connector.py` and deploy on commits to the reviewed production branch. Set USAGE_DB to /var/data/usage.sqlite3 on a persistent disk. Keep one instance and one worker for the shared in-memory cache. An ephemeral filesystem resets counters on redeploy. RENDER_EXTERNAL_HOSTNAME is recognised automatically.
2. TESTER_TOKENS lists only identities allowed to spend credits. Set comma-separated, distinct, high-entropy values in Render. Review and rotate any tokens previously distributed for free access before enabling paid requests. Leave the list empty to prohibit spending. Authorised MCP clients send one `Authorization: Bearer <tester-token>` header in the connection settings. Missing or invalid credentials confer public access only. The server checks authorisation before every paid provider request. The internal refresh route uses its own secret. GET or HEAD /health is free and suitable for UptimeRobot.
3. Set provider keys exclusively on Render. TFL_APP_KEY and optional TFL_APP_KEY_2 raise the anonymous rate limit. FR24 defaults to disabled. After checking licence and budget, set FR24_API_TOKEN, FR24_MODE=production, FR24_DAILY_CAP and PER_TOKEN_DAILY_CAP. Missing or zero limits allow no paid requests. A cap counts actual outbound calls, including failures and the second query when checking for a landing. The limits reset at midnight UTC. Provider credits vary by response size.
4. Verify [health](https://flight-planner-pf5y.onrender.com/health) and run `python test_connector.py https://flight-planner-pf5y.onrender.com/mcp` for anonymous discovery and free calls. Refresh the custom MCP connection after schema changes. A saved plugin and a deployed server are separate releases.

Run `python usage.py` on the host to read daily UTC totals. Tool logs include the tool, airport, outcome and credits. Quotas use a token digest. Journey responses containing addresses are excluded from disk caching. Conversations remain in ChatGPT. TfL receives the requested destination for routing. FR24 receives the confirmed flight identifier and time window. Credits use the [FR24 published rates](https://fr24api.flightradar24.com/docs/credit-overview/) for valid responses. A provider failure with unknown billing records zero known credits and an error. Reconcile with the provider for billing. OpenSky counters record HTTP calls and errors without inferring unreported credits.

## Tool contract

| Tool | Inputs and interpretation |
| --- | --- |
| check_passport | Country or explicit eGate use. Withholding both uses standard staffed desks. Eligibility is indicative. |
| show_traveller_form | Prefill only explicit fields. The form confirms the search, party, queue choice and ranking. |
| find_flights | From city or IATA, destination_city, mode, arrival_date, dated arrive_by or local departure date, party and bags. Returns a provider plan and any available historical leads. The optional scheduled_legs mode is London only. |
| check_search_coverage | Pass flight and/or hotel logs with provider outcomes. Returns pending tasks with provider and search type, completed and empty searches, gaps and readiness for comparison. Stateless and local. |
| compare_itineraries | Pass the search, all dated offers, landing_local (legacy landing_london accepted), fare_scope, one currency and optional address. Use arrival_day, cost, duration, connections or deadline. Only eligible trips can win. A missing transfer minimum or separate tickets require review. |
| plan_trip | Dated landing, terminal, destination and optional deadline. Supply avoid_lines, landing_delay_min or border_queue_min to model changes. Clock-only deadlines stay on the original landing day. The reverse search reserves the requested buffer. |
| check_hotel_arrival | Exact hotel, transport, door time and source or onward route inputs, and matched booking_details or policy. Returns hotel time, provenance, advice and available drafts. |
| predict_pickup | Dated touchdown, optional terminal at the five international hubs, checked bags and any timing overrides. Returns local dates and a planning window. London requires a terminal and a customs walk for a pickup prediction. |
| flight_info | Only a confirmed flight with scheduled arrival date. Match FR24 full live positions for ETA or recent light flight summaries for touchdown. Supply baseline_landing for the 15-minute trigger and origin with departure_local for the hourly window. Pre-departure flights may have no observation. There is no invented live estimate. |
| line_status | Accepts airport defaults, line IDs or TfL modes, including national-rail. Feed returned avoid_lines into replanning. A stateless manual or scheduled recheck carries its own original baseline, route and trip details. |

Use YYYY-MM-DD HH:MM with the airport's local date and an explicit offset during a repeated hour. IANA zones come from airport metadata and [airport files](air/airports/). New ground transport airports need one enabled registry file, matching station and demand data, and suitable routing and status adapters. The current adapters target UK arrivals served by TfL. Restart to reload configuration. Change an enabled flag to remove coverage. Unsupported ground arrivals return the enabled list.

Flight comparison measures elapsed departure-to-landing minutes across zones. Its delay scenario adds 15 minutes by default before computing the ground route and spare time. Normal transfer windows are 35–250 minutes inclusive and long connections 230–1450 minutes. Never treat a historic flight or a transfer window as ticket availability. The search flags observations over 28 days old or from another [IATA season](https://airtechzone.iata.org/aidm_model/24.2/EARoot/EA6/EA3/EA1/EA1/EA12/EA15967.htm).

## Data rights and refresh

* [OpenSky terms](https://opensky-network.org/about/terms-of-use) require prior written agreement for operational REST use. Confirm rights to use, retain and commit derived history before enabling it. Review the upstream profiles and their existing public history separately. This change does not publish new observations or remove earlier commits.
* [Flightradar24 terms](https://www.flightradar24.com/terms-of-service) restrict redistribution of raw data. Review the subscription and the intended tester use. Credit Flightradar24. Status is used solely for confirmed flight planning. The shared cache serves derived status for 15 minutes per flight, scheduled arrival date and airport. It is never written to the history database. See [storage rules](https://fr24api.flightradar24.com/docs/storage-rules).
* [TfL Transport Data Service](https://tfl.gov.uk/corporate/terms-and-conditions/transport-data-service) attribution is included in responses. Powered by TfL Open Data. Contains OS data © Crown copyright and database rights 2016. Geomni UK Map data © and database rights 2019. Confirm any additional rail or third-party conditions before rollout.

The existing repository is public. The [weekly workflow](.github/workflows/refresh_profile.yml) refuses to commit new licensed tables there. It runs Mondays at 03:23 UTC on opted-in private main branches. Use a private GitHub source linked to Render with the appropriate rights. Grant Actions contents write access there. Set OPENSKY_LICENSED=true as a repository variable and on Render. Set OPENSKY_CLIENT_ID, OPENSKY_CLIENT_SECRET and a dedicated random REFRESH_TOKEN on Render. Put only the corresponding refresh bearer in the private Actions secret TRIPLANNER_REFRESH_TOKEN. Do not grant this credential to travel testers. The unrelated legacy manual FR24 collection workflows are not used by Triplanner. Do not configure provider credentials in Actions.

The workflow polls the isolated, authenticated /internal/refresh job. Render stages the weekly profile in a temporary directory, checks complete coverage, extracts actual local last-seen dates, and keeps prior observations of flights absent this week. Only allowlisted aggregates return to the private workflow. It validates and commits them, triggering Render's GitHub deployment. No provider secrets or raw tracks enter the archive. The initial search uses observation weekdays within the recorded UTC period. When a weekday repeats locally, uncertain leads carry a null last_seen and bounds last_seen_from and last_seen_to. Access dates never stand in for operating dates.

## London model and calibration

The model assumes 10 minutes to deplane and 10 to walk to the border. It shifts incoming passenger demand by the same 20 minutes. Bag unloading overlaps immigration. The model estimates additional baggage time using the landing-relative baggage readiness and a five-minute minimum. Exit and station walks are separate.

Effective desk equivalents are 19, 23, 27 and 24 for Heathrow T2 through T5. Gatwick retains 30 North and 15 South. Desk throughput is assumed to be 30 passengers per hour. The model uses historical eGate counts and three passengers per minute per gate. For each terminal and channel, mean hourly demand selects a capacity tier of 70%, 85% or 100%. The ceiling before 07:00 London time is 85%. The 04:00 reset preserves passengers still walking to the border. A residual queue suppresses automatic prediction for the affected operational day. A weekly overload also blocks predictions. Explicit what-if minutes remain available.

The default search stress test adds 15 minutes to landing. The separate 15-minute meeting buffer is required when recommending a flight. Both are configurable. A known actual landing in plan_trip needs no extra delay allowance.

The Heathrow target is at least 95% of modelled staffed passengers waiting at most 90 minutes overall. The bundled sample covers 7–13 December 2026. Peak-hour performance is reported separately. These are in-sample model checks. Physical desk counts, real queues, staffing rosters and on-time probabilities have not been measured. No new passenger transfer proportions have been fabricated.
