"""Public HTTP smoke check. No credentials, FR24 or flight-search connector."""
import sys
from urllib.parse import urlsplit
import requests


def main():
    url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000/mcp"
    parts = urlsplit(url)
    if parts.scheme != "https" and parts.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise SystemExit("Use HTTPS for remote MCP")
    headers = {"Accept": "application/json, text/event-stream"}

    def rpc(method, params):
        r = requests.post(url, json=dict(jsonrpc="2.0", id=1, method=method, params=params),
                          headers=headers, timeout=40, allow_redirects=False)
        r.raise_for_status()
        return r.json()["result"]

    tools = rpc("tools/list", {})["tools"]
    if {t["name"] for t in tools} != {"show_traveller_form", "check_passport", "flight_info", "plan_trip", "predict_pickup",
                                     "find_flights", "check_search_coverage", "compare_itineraries", "line_status",
                                     "check_hotel_arrival"}:
        raise SystemExit("Incomplete Triplanner tool inventory")
    print("Tools", [t["name"] for t in tools])
    indexed = {t["name"]: t for t in tools}
    finder = indexed["find_flights"]
    compare = indexed["compare_itineraries"]
    assert {"route_legs", "route_outcomes"} <= finder["inputSchema"]["properties"].keys()
    assert {"route_legs", "quote_pages"} <= compare["inputSchema"]["properties"].keys()
    assert "resourceUri" not in finder["_meta"]["ui"]
    uri = compare["_meta"]["ui"]["resourceUri"]
    assert "openai/outputTemplate" not in finder["_meta"]
    assert "passenger_results" in rpc("resources/read", {"uri": uri})["contents"][0]["text"]
    form = next(t for t in tools if t["name"] == "show_traveller_form")
    ui = rpc("resources/read", {"uri": form["_meta"]["ui"]["resourceUri"]})["contents"][0]
    assert ui["mimeType"] == "text/html;profile=mcp-app" and "ui/message" in ui["text"]
    criteria = {"origin": "Shanghai", "arrive_by": "2026-12-24 10:00"}
    intake = rpc("tools/call", dict(name="show_traveller_form", arguments=criteria))["structuredContent"]
    assert not intake["departure_date"] and intake["checked_bags"] is None
    flexible = rpc("tools/call", dict(name="find_flights", arguments=criteria))["structuredContent"]
    for day in ("2026-12-23", "2026-12-24"):
        for route in ("direct-LGW", "DXB-LHR", "AUH-LHR", "DOH-LHR"):
            assert "published schedules:" + day + "/" + route in flexible["search_plan"]
    print("Traveller form and two-day search plan OK")
    for name, arguments in [
        ("check_passport", {"airport": "LHR"}),
        ("find_flights", {"origin": "Shanghai", "date": "2027-01-14"}),
        ("line_status", {"airport": "LGW", "lines": ["Gatwick Express"]}),
    ]:
        result = rpc("tools/call", dict(name=name, arguments=arguments))
        if result.get("isError"):
            raise SystemExit(result["content"][0]["text"])
        print(name, result["content"][0]["text"][:500])
        if name == "find_flights":
            historic = result["structuredContent"]
            check = rpc("tools/call", dict(name="check_search_coverage", arguments={"search": historic["search"]}))
            if check.get("isError") or set(check["structuredContent"]["pending"]) != set(historic["search_plan"]):
                raise SystemExit("Search plan and coverage do not agree")


if __name__ == "__main__":
    main()
