# Triplanner acceptance checks

Run `python -m unittest discover -v` for the server and authenticated HTTP fixtures. Use the following chat checks in a private test session after the review branch is deployed. Never spend live FR24 credits on an unconfirmed flight. Use fixtures for failure, cap and disruption cases. The offline suite cannot establish actual connector inventory, ChatGPT scheduling or conversational behaviour.

| Case | Exercise | Expected result |
| --- | --- | --- |
| 1 | “Our family of four is flying from Shanghai to our London hotel.” Supply the hotel postcode, calendar date, queue preference and bags. Confirm and choose cost. | One traveller form. The button confirms the trip. No second questionnaire. Search history first. Pass the dated connector results to comparison. With five suitable fixture fares, show five verified lines and a recommendation. “Just pick one” reuses results and identifies cheapest and shortest. |
| 2 | “From Beijing, when must I land to reach London Bridge on Thursday at 10?” Confirm the exact date and ticket terminal. | Report the buffered latest landing, arrival date, TfL route, station and available backup. |
| 3 | “I drive a pickup car. When should I meet BA298?” | Ask for the missing date and other required details together before any live call. |
| 4 | “I land at Manchester.” | Say “not covered yet” and list Heathrow and Gatwick. |
| 5 | Decline passport country and eGate information. | State that the standard staffed queue is used. |
| 6 | Simulate a confirmed flight with FR24 timeout. | Identify the source and error. No invented ETA or pickup. |
| 7 | Exhaust either cap, then request a new flight. | Say “live data limit reached today” and label any historic or ticket-based model fallback. A shared cache hit costs nothing. |
| 8 | Land at 23:55 with bags and an exit walk. | Pickup and range carry the next local date. |
| 9 | Suspend Gatwick Express with a Thameslink alternative. | Show the disruption and exclude the suspended service from routing. |
| 10 | Start a fresh chat using only the filled recheck prompt from the skill. | Compare with the original landing, give the changed plan or “No change”, and on landing remind the user to stop the task. |
| 11 | Repeat case 1 without any flight connector. | Check dated airline or airport timetables and cite source URLs. Missing prices display as Unpriced. Repeat without web access and verify labelled historical leads, hub gaps and no recommendation. |
| 12 | Connect with No authentication, including when TESTER_TOKENS is empty. | Discover ten tools and complete free planning. Missing and invalid tokens cannot reserve FR24 credits. |
| 13 | Populate the FR24 fixture cache using an authorised request. Repeat anonymously before and after expiry. | The cache hit is labelled. The expired entry requires authorisation. No public request contacts FR24. |
| 14 | Plan Beijing to London with checked bags using the bundled historical data and Trip.com. | After the general search, direct and AUH, DOH, DXB, HKG and SIN remain pending. Both EK307 and EK309 have uncertain dates. Compare all dated offers after checking coverage, count overlaps once and distinguish timing from transfer eligibility. |
| 15 | Simulate one failed hub search and one successful empty search. | Retry the failed hub once. Identify any remaining failure by hub, label coverage partial, and leave the empty result distinct. Never claim a missing flight is sold out. |
| 16 | Switch from Booking.com to Expedia during flight shopping and add an explicitly requested hotel stay. | Each active provider keeps its own pending searches. An accommodation result only closes the corresponding stay. Report missing tools and unsupported filters. |
| 17 | Supply the same flight from two providers at different fares. | Check each provider's reported hits before deduplication. Preserve the source of the cheaper comparable fare. |
| 18 | Choose Paris or New York, then a different city. | Update the artwork, city, local clock and airport options. These unsupported cities are preview-only. Disable search and show Coming soon. |
| 19 | Skip the address with 27 family offers, direct and connecting. | Compare every distinct offer. List every targeted and returned hub, even outside the top five. Separate party prices, per-person prices and unverified amounts. |
| 20 | Choose London airport arrival, then add a hotel later. | Estimate airport exit with a labelled walk allowance. Reuse the existing offers for the address and do not repeat the flight search. |
| 21 | Open the London airport picker, clear all, choose one and then select all. | Only Heathrow and Gatwick are selectable. Stansted, Luton, London City and Southend remain grey and labelled Coming soon. At least one supported airport is required. |
| 22 | Prefill STN, then compare offers including a cheap STN flight and an eligible flight to LGW via DXB. | Ask the traveller to select a supported airport before searching. Skip the STN offer and keep the Gatwick connection via Dubai visible. |
| 23 | Search Shanghai to DXB, DOH, AUH, HKG and SIN with an arrival deadline. | Each destination uses its own local clock, direct and general queries and targeted transfer searches. The same supported destination is recommended. No UK passport questions. |
| 24 | Choose chauffeur pickup with checked bags and a late landing. Repeat with no terminal. | Show a dated estimated meeting time, driver ready time and range with explicit assumptions. Flag the unknown terminal and wider window. |
| 25 | Request public transport at any of the five international hubs. | Mark it Coming soon and make no TfL request. London transport continues to work. |
| 26 | Compare staffed and eGate pickups at DXB, DOH and AUH. | Show the local time, modelled queue and service time, uncalibrated status and driver window. Use staffed desks when unsure. Keep the choice out of provider searches. |
| 27 | Try an unknown Dubai terminal, then Hong Kong and Singapore. | Estimate the latest Dubai clearance without confirming a terminal. Keep the provisional 20 minutes for HKG and SIN. A supplied override replaces passport control time. |

## Interactive journey checks

Run `python test_widgets.py` and select a sample in the local host.

- **Plan a trip** confirms an arrival date with no clock or address. With six eligible flights, show the first five queue alerts and preserve all six in All. Check the previous-evening reminder for an early Thursday departure.
- **Door-to-door** shows a deadline only after choosing Arrive by. Compare a car and a public transport route to the same property. Changing transport requires a new estimate.
- **Airport exit & pickup** presents a single inbound flight, arrivals hall and pickup separately. The driver and traveller receive different drafts. Copying a draft never sends it.
- **Check hotel arrival** asks only for hotel and transport. Check early, normal, after closing, overnight and unknown policies against the hotel ETA. Check the returned source. With a connected host, verify a matching property ID invokes Booking.com details or the official hotel page is opened. Never use checkout as a check-in cutoff.

The tests in test_arrival_flows.py and test_triplanner.py use synthetic connector fares, times and transport responses. The historical shortlist reads the repository's bundled observation tables. The package validator checks the skill and MCP binding separately.
