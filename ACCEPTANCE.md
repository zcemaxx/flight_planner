# Triplanner acceptance checks

Run `python -m unittest discover -v` for the server and authenticated HTTP fixtures. Use the following chat checks in a private test session after the review branch is deployed. Never spend live FR24 credits on an unconfirmed flight. Use fixtures for failure, cap and disruption cases. The offline suite cannot establish actual connector inventory, ChatGPT scheduling or conversational behaviour.

| Case | Exercise | Expected result |
| --- | --- | --- |
| 1 | “Our family of four is flying from Shanghai to our London hotel.” Supply the hotel postcode, calendar date, queue preference and bags. Confirm and choose cost. | One intake message, recap and pause. Search history first. Pass the dated connector results to comparison. With five suitable fixture fares, show five verified lines and a recommendation. “Just pick one” reuses results and identifies cheapest and shortest. |
| 2 | “From Beijing, when must I land to reach London Bridge on Thursday at 10?” Confirm the exact date and ticket terminal. | Report the buffered latest landing, arrival date, TfL route, station and available backup. |
| 3 | “I drive a pickup car. When should I meet BA298?” | Ask for the missing date and other required details together before any live call. |
| 4 | “I land at Manchester.” | Say “not covered yet” and list Heathrow and Gatwick. |
| 5 | Decline passport country and eGate information. | State that the standard staffed queue is used. |
| 6 | Simulate a confirmed flight with FR24 timeout. | Identify the source and error. No invented ETA or pickup. |
| 7 | Exhaust either cap, then request a new flight. | Say “live data limit reached today” and label any historic or ticket-based model fallback. A shared cache hit costs nothing. |
| 8 | Land at 23:55 with bags and an exit walk. | Pickup and range carry the next local date. |
| 9 | Suspend Gatwick Express with a Thameslink alternative. | Show the disruption and exclude the suspended service from routing. |
| 10 | Start a fresh chat using only the filled recheck prompt from the skill. | Compare with the original landing, give the changed plan or “No change”, and on landing remind the user to stop the task. |
| 11 | Repeat case 1 without any flight connector. | Show “historically operated, not verified”, no prices and a suggestion to connect flight search. |
| 12 | Connect with No authentication, including when TESTER_TOKENS is empty. | Discover eight tools and complete free planning. Missing and invalid tokens cannot reserve FR24 credits. |
| 13 | Populate the FR24 fixture cache using an authorised request. Repeat anonymously before and after expiry. | The cache hit is labelled. The expired entry requires authorisation. No public request contacts FR24. |
| 14 | Plan Beijing to London with checked bags using the bundled historical data and Trip.com. | After the general search, direct and AUH, DOH, DXB, HKG and SIN remain pending. Both EK307 and EK309 have uncertain dates. Compare all dated offers after checking coverage, count overlaps once and distinguish timing from transfer eligibility. |
| 15 | Simulate one failed hub search and one successful empty search. | Identify the failure by hub, label coverage partial, and leave the empty result distinct. Never claim a missing flight is sold out. |
| 16 | Switch from Booking.com to Expedia during flight shopping and add an explicitly requested hotel stay. | Each active provider keeps its own pending searches. An accommodation result only closes the corresponding stay. Report missing tools and unsupported filters. |
| 17 | Supply the same flight from two providers at different fares. | Check each provider's reported hits before deduplication. Preserve the source of the cheaper comparable fare. |

The new tests in test_triplanner.py use synthetic connector fares, times and transport responses. The historical shortlist reads the repository's bundled observation tables. The package validator checks the skill and MCP binding separately.
