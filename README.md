# Triplanner

Triplanner is a private ChatGPT plugin for Heathrow and Gatwick travellers and pickup drivers. ChatGPT follows [the skill](triplanner/skills/triplanner/SKILL.md). The existing Python MCP service owns calculations, airport data and provider integrations. There is no application UI, OpenAI API key, separate user account or booking operation.

## Try it locally

Use Python 3.12. From a virtual environment in this checkout run

```sh
python -m pip install -r requirements.txt PyYAML
python validate_data.py
python -m unittest discover -v
python package_plugin.py
```

The tests run offline. Fixtures include five dated party fares, a Thursday meeting, missed connections, scheduled rechecks, disruptions, daylight saving changes, authentication and FR24 failures and limits. See [acceptance checks](ACCEPTANCE.md) for the conversations to rehearse after deployment. The packager validates the manifests, skill, icons and ZIP contents. Only the five files in [triplanner/](triplanner/) go into `dist/triplanner.zip`. The [OpenAI plugin format](https://developers.openai.com/plugins/build/plugins) binds the skill to the remote Streamable HTTP endpoint with a per-tester bearer credential. This is a private integration.

For a local server, copy .env.example to .env and set TESTER_TOKENS to one locally generated random test value. Run `python agent_connector.py`. The MCP address is http://127.0.0.1:8000/mcp. For an optional smoke check, set TRIPLANNER_TOKEN in a second terminal to the same value and run `python test_connector.py`. This makes a TfL status request. It skips FR24. Never put a tester token in chat, a URL, source control or the plugin archive.

## Render rollout

The review branch leaves the existing service unchanged. After approval use the existing GitHub-linked service. The [Render Blueprint](render.yaml) documents the desired single-instance deployment with persistent storage. Review its paid plan and disk settings before applying. Do not create a duplicate service. Use [Render's Blueprint reference](https://render.com/docs/blueprint-spec) for the equivalent dashboard fields.

1. Configure the existing service to build with `python -m pip install -r requirements.txt`, start with `python agent_connector.py` and deploy on commits to the reviewed production branch. Set USAGE_DB to /var/data/usage.sqlite3 on a persistent disk. Keep one instance and one worker for the shared in-memory cache. An ephemeral filesystem resets counters on redeploy. RENDER_EXTERNAL_HOSTNAME is recognised automatically.
2. Set TESTER_TOKENS to comma-separated, distinct, high-entropy values in Render. Replace the former optional CONNECTOR_KEY. Rotate or revoke by changing this list. With an empty list MCP rejects all requests, including discovery. The only public endpoint is GET or HEAD /health. Use it for UptimeRobot. It never contacts providers.
3. Set provider keys exclusively on Render. TFL_APP_KEY and optional TFL_APP_KEY_2 raise the anonymous rate limit. FR24 defaults to disabled. After checking licence and budget, set FR24_API_TOKEN, FR24_MODE=production, FR24_DAILY_CAP and PER_TOKEN_DAILY_CAP. Missing or zero limits allow no paid requests. A cap counts actual outbound calls, including failures and the second query when checking for a landing. The limits reset at midnight UTC. Provider credits vary by response size.
4. Verify [health](https://flight-planner-pf5y.onrender.com/health), then authenticated discovery of seven tools at the endpoint in [mcp.json](triplanner/mcp.json). Reconnect the plugin after the schema changes. Each tester enters only their own token in the host's secure connection flow. A saved plugin and a deployed server are separate releases.

Run `python usage.py` on the host to read daily UTC totals. Tool logs include the tool, airport, outcome and credits. Quotas use a token digest. Journey responses containing addresses are excluded from disk caching. Conversations remain in ChatGPT. TfL receives the requested destination for routing. FR24 receives the confirmed flight identifier and time window. Credits use the [FR24 published rates](https://fr24api.flightradar24.com/docs/credit-overview/) for valid responses. A provider failure with unknown billing records zero known credits and an error. Reconcile with the provider for billing. OpenSky counters record HTTP calls and errors without inferring unreported credits.

## Tool contract

| Tool | Inputs and interpretation |
| --- | --- |
| check_passport | Country or explicit eGate use. Withholding both uses standard staffed desks. Eligibility is indicative. |
| find_flights | Origin city or IATA and local departure date. The historical search has no provider cost. It joins individual observed legs by hub. It cannot confirm a through itinerary. Optional legacy scheduled_legs mode instead tests supplied legs on a local arrival date. |
| compare_itineraries | Pass a successful flight connector's dated offers, party totals in one currency, departure_date and shortlisted flight strings. A different departure date cannot verify a candidate. Use cost, duration, connections or deadline. Only eligible trips can win. A missing transfer minimum or separate tickets require review. Hotel-only trips may omit the deadline. |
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

The workflow polls the isolated, authenticated /internal/refresh job. Render stages the weekly profile in a temporary directory, checks complete coverage, extracts actual local last-seen dates, and keeps prior observations of flights absent this week. Only allowlisted aggregates return to the private workflow. It validates and commits them, triggering Render's GitHub deployment. No provider secrets or raw tracks enter the archive. With refresh disabled the initial search reads the upstream weekly aggregates, using observation weekdays within the recorded UTC period and excluding ambiguous dates. Access dates never stand in for operating dates.

## Model and calibration

The model assumes 10 minutes to deplane and 10 to walk to the border. It shifts incoming passenger demand by the same 20 minutes. Bag unloading overlaps immigration. The model estimates additional baggage time using the landing-relative baggage readiness and a five-minute minimum. Exit and station walks are separate.

Effective desk equivalents are 19, 23, 27 and 24 for Heathrow T2 through T5. Gatwick retains 30 North and 15 South. Desk throughput is assumed to be 30 passengers per hour. The model uses historical eGate counts and three passengers per minute per gate. For each terminal and channel, mean hourly demand selects a capacity tier of 70%, 85% or 100%. The ceiling before 07:00 London time is 85%. The 04:00 reset preserves passengers still walking to the border. A residual queue suppresses automatic prediction for the affected operational day. A weekly overload also blocks predictions. Explicit what-if minutes remain available.

The default search stress test adds 15 minutes to landing. The separate 15-minute meeting buffer is required when recommending a flight. Both are configurable. A known actual landing in plan_trip needs no extra delay allowance.

The Heathrow target is at least 95% of modelled staffed passengers waiting at most 90 minutes overall. The bundled sample covers 7–13 December 2026. Peak-hour performance is reported separately. These are in-sample model checks. Physical desk counts, real queues, staffing rosters and on-time probabilities have not been measured. No new passenger transfer proportions have been fabricated.
