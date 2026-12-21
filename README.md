# Triplanner

Triplanner is a public MCP service for Heathrow and Gatwick travellers and pickup drivers. ChatGPT can use [the skill](triplanner/skills/triplanner/SKILL.md) in a separately packaged plugin. The Python service owns calculations, airport data and provider integrations. There is no application UI, OpenAI API key, separate user account or booking operation.

## Connect on ChatGPT web

In [Plugins](https://chatgpt.com/plugins), choose **+ → Add custom MCP server**. Use **Triplanner** as the name, **https://flight-planner-pf5y.onrender.com/mcp** as the server URL and **No authentication**. Review the permissions before creating the connection. This registers the tools and server instructions. The separate ZIP also contains the detailed conversation skill. See [OpenAI's connection guide](https://developers.openai.com/api/docs/guides/custom-mcp-server).

Anyone with the URL can discover all eight tools, check passport queues, search history, check search coverage, compare supplied flights, plan journeys, predict pickups, check TfL and look up supplied tickets. Confirmed-flight status already in the shared 15-minute cache is labelled with its source and possible age. A cache miss can only spend credits on an authorised connection. The public ChatGPT connection cannot start a paid lookup. When live status is unavailable, provide a dated landing from the ticket or a passenger update for a clearly labelled scenario.

## Flight searches with Trip.com

Connect Trip.com in the same ChatGPT session. ChatGPT runs the existing Trip.com plugin. The Triplanner server prepares requests and checks the outcomes the host reports. It has no direct access to Trip.com inventory or the host's call log.

1. Call `find_flights` with an origin, departure date, passenger breakdown and checked bags. Keep the returned `search` object. The `search_plan` maps each ID to Trip.com `search_flights` arguments. Search each covered arrival airport separately so a capped response for one airport cannot hide the other. Run general, zero-transfer and targeted one-transfer requests. Long-layover searches omit direct requests. The hub and arrival airport pairs come from both observed legs before the 20-row display limit.
2. Run each request separately. Append an entry such as `{"id":"general-LHR","status":"results"}` to `search.attempts` for each actual call. Use `empty` for successful zero results, `failed` for errors or `partial` for incomplete coverage. Include a short `detail` for problems. Pass `search` to `check_search_coverage`. Run the pending queries and check again. The last attempt for each ID wins.
3. Pass the same `search` and all supported dated offers to `compare_itineraries`. The server rechecks the plan and withholds a recommendation while calls are pending or all have failed. Each search marked `results` must have a matching dated offer. Mark unsupported multi-transfer results as partial and disclose gaps. Matching flights, schedules and transfer terms share the cheapest submitted fare. The comparison accepts 42 unique shopping options per call. A standalone comparison without `search` has unreported coverage and accepts 20 unique options. Neither mode establishes market-wide availability.

## Try it locally

Use Python 3.12. From a virtual environment in this checkout run

```sh
python -m pip install -r requirements.txt PyYAML
python validate_data.py
python -m unittest discover -v
python package_plugin.py
```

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
| find_flights | Origin city or IATA, local departure date, passengers (default one adult) and checked_bags. Returns unverified historical leads and Trip.com requests. Optional legacy scheduled_legs mode tests supplied legs on a local arrival date. |
| check_search_coverage | Pass the search object with reported attempts. Returns pending IDs, the next request, completed and empty searches, gaps and readiness for comparison. Stateless and local. |
| compare_itineraries | Pass search, dated offers, party totals in one currency, departure_date and shortlisted flight strings. A different departure date cannot verify a candidate. Use cost, duration, connections or deadline. Only eligible trips can win. A missing transfer minimum or separate tickets require review. Hotel-only trips may omit the deadline. |
| plan_trip | Dated landing, terminal, destination and optional deadline. Supply avoid_lines, landing_delay_min or border_queue_min to model changes. Clock-only deadlines stay on the original landing day. The reverse search reserves the requested buffer. |
| predict_pickup | Dated touchdown, bags and walk minutes including customs. The default taxi estimate is 10 minutes and the pickup planning interval is ±15 minutes. Both assumptions live in airport configuration. Supply assistance minutes from the passenger if needed. |
| flight_info | Only a confirmed flight with scheduled arrival date. Match FR24 full live positions for ETA or recent light flight summaries for touchdown. Supply baseline_landing for the 15-minute trigger and origin with departure_local for the hourly window. Pre-departure flights may have no observation. There is no invented live estimate. |
| line_status | Accepts airport defaults, line IDs or TfL modes, including national-rail. Feed returned avoid_lines into replanning. A stateless manual or scheduled recheck carries its own original baseline, route and trip details. |

Use YYYY-MM-DD HH:MM with the airport's local date and an explicit offset during a repeated hour. IANA zones come from airport metadata and [airport files](air/airports/). New airports need one enabled registry file, matching station and demand data, and suitable routing and status adapters. The current adapters target UK arrivals served by TfL. Restart to reload configuration. Change an enabled flag to remove coverage. Unsupported arrivals return the enabled list.

Flight comparison measures elapsed departure-to-landing minutes across zones. Its delay scenario adds 15 minutes by default before computing the ground route and spare time. Normal transfer windows are 35–250 minutes inclusive and long connections 230–1450 minutes. Never treat a historic flight or a transfer window as ticket availability. The search flags observations over 28 days old or from another [IATA season](https://airtechzone.iata.org/aidm_model/24.2/EARoot/EA6/EA3/EA1/EA1/EA12/EA15967.htm).

## Data rights and refresh

* [OpenSky terms](https://opensky-network.org/about/terms-of-use) require prior written agreement for operational REST use. Confirm rights to use, retain and commit derived history before enabling it. Review the upstream profiles and their existing public history separately. This change does not publish new observations or remove earlier commits.
* [Flightradar24 terms](https://www.flightradar24.com/terms-of-service) restrict redistribution of raw data. Review the subscription and the intended tester use. Credit Flightradar24. Status is used solely for confirmed flight planning. The shared cache serves derived status for 15 minutes per flight, scheduled arrival date and airport. It is never written to the history database. See [storage rules](https://fr24api.flightradar24.com/docs/storage-rules).
* [TfL Transport Data Service](https://tfl.gov.uk/corporate/terms-and-conditions/transport-data-service) attribution is included in responses. Powered by TfL Open Data. Contains OS data © Crown copyright and database rights 2016. Geomni UK Map data © and database rights 2019. Confirm any additional rail or third-party conditions before rollout.

The existing repository is public. The [weekly workflow](.github/workflows/refresh_profile.yml) refuses to commit new licensed tables there. It runs Mondays at 03:23 UTC on opted-in private main branches. Use a private GitHub source linked to Render with the appropriate rights. Grant Actions contents write access there. Set OPENSKY_LICENSED=true as a repository variable and on Render. Set OPENSKY_CLIENT_ID, OPENSKY_CLIENT_SECRET and a dedicated random REFRESH_TOKEN on Render. Put only the corresponding refresh bearer in the private Actions secret TRIPLANNER_REFRESH_TOKEN. Do not grant this credential to travel testers. The unrelated legacy manual FR24 collection workflows are not used by Triplanner. Do not configure provider credentials in Actions.

The workflow polls the isolated, authenticated /internal/refresh job. Render stages the weekly profile in a temporary directory, checks complete coverage, extracts actual local last-seen dates, and keeps prior observations of flights absent this week. Only allowlisted aggregates return to the private workflow. It validates and commits them, triggering Render's GitHub deployment. No provider secrets or raw tracks enter the archive. The initial search uses observation weekdays within the recorded UTC period. When a weekday repeats locally, uncertain leads carry a null last_seen and bounds last_seen_from and last_seen_to. Access dates never stand in for operating dates.

## Model and calibration

The model assumes 10 minutes to deplane and 10 to walk to the border. It shifts incoming passenger demand by the same 20 minutes. Bag unloading overlaps immigration. The model estimates additional baggage time using the landing-relative baggage readiness and a five-minute minimum. Exit and station walks are separate.

Effective desk equivalents are 19, 23, 27 and 24 for Heathrow T2 through T5. Gatwick retains 30 North and 15 South. Desk throughput is assumed to be 30 passengers per hour. The model uses historical eGate counts and three passengers per minute per gate. For each terminal and channel, mean hourly demand selects a capacity tier of 70%, 85% or 100%. The ceiling before 07:00 London time is 85%. The 04:00 reset preserves passengers still walking to the border. A residual queue suppresses automatic prediction for the affected operational day. A weekly overload also blocks predictions. Explicit what-if minutes remain available.

The default search stress test adds 15 minutes to landing. The separate 15-minute meeting buffer is required when recommending a flight. Both are configurable. A known actual landing in plan_trip needs no extra delay allowance.

The Heathrow target is at least 95% of modelled staffed passengers waiting at most 90 minutes overall. The bundled sample covers 7–13 December 2026. Peak-hour performance is reported separately. These are in-sample model checks. Physical desk counts, real queues, staffing rosters and on-time probabilities have not been measured. No new passenger transfer proportions have been fabricated.
