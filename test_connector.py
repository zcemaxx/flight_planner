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
    if {t["name"] for t in tools} != {"check_passport", "flight_info", "plan_trip", "predict_pickup",
                                       "find_flights", "check_search_coverage", "compare_itineraries", "line_status"}:
        raise SystemExit("Incomplete Triplanner tool inventory")
    print("Tools", [t["name"] for t in tools])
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
