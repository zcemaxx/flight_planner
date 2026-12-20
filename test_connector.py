"""Optional HTTP smoke check. Never invokes FR24 or a flight-search connector."""
import os
import sys
from urllib.parse import urlsplit
import requests


def main():
    url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000/mcp"
    parts = urlsplit(url)
    if parts.scheme != "https" and parts.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise SystemExit("Use HTTPS for remote MCP")
    token = os.environ.get("TRIPLANNER_TOKEN")
    if not token:
        raise SystemExit("Set TRIPLANNER_TOKEN in this terminal")
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}

    def rpc(method, params):
        r = requests.post(url, json=dict(jsonrpc="2.0", id=1, method=method, params=params),
                          headers=headers, timeout=40, allow_redirects=False)
        r.raise_for_status()
        return r.json()["result"]

    tools = rpc("tools/list", {})["tools"]
    print("Tools", [t["name"] for t in tools])
    for name, arguments in [
        ("check_passport", {"egate": True, "airport": "LHR"}),
        ("find_flights", {"origin": "Shanghai", "date": "2027-01-14"}),
        ("line_status", {"airport": "LGW", "lines": ["Gatwick Express"]}),
    ]:
        result = rpc("tools/call", dict(name=name, arguments=arguments))
        if result.get("isError"):
            raise SystemExit(result["content"][0]["text"])
        print(name, result["content"][0]["text"][:500])


if __name__ == "__main__":
    main()
