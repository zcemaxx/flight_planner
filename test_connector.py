"""
Check agent_connector.py with live TfL data, the way Claude would call it.
Start the connector first in another terminal:  python agent_connector.py
Then run:                                        python test_connector.py
Through a tunnel or host:                        python test_connector.py https://xxxx.trycloudflare.com/mcp
About 15 TfL requests.
"""
import asyncio
import json
import sys

from mcp import Client

CALLS = [
    ("check_passport", {"nationality": "Chinese"}),
    ("flight_info", {"flight_number": "MU551", "date": "2026-12-17"}),
    ("plan_trip", {"airport": "LHR", "terminal": "T3", "landing": "2026-12-17 07:05",
                   "destination": "SE1 9RA", "arrive_by": "10:00", "passport": "Chinese", "checked_bags": True}),
    ("find_flights", {"origin": "Shanghai", "date": "2026-12-17", "destination": "SE1 9RA",
                      "arrive_by": "19:00", "passport": "Chinese"}),
    ("station_help", {"station": "London Bridge", "from_place": "JubWB", "to_place": "A-DUK"}),
    ("line_status", {"lines": ["Jubilee", "Elizabeth line"]}),
]


async def main():
    url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000/mcp"
    async with Client(url) as c:
        tools = await c.list_tools()
        print("Tools:", ", ".join(t.name for t in tools.tools), "\n")
        for name, args in CALLS:
            r = await c.call_tool(name, args)
            text = r.content[0].text
            print(f"=== {name}  {'ERROR' if r.is_error else 'ok'}")
            try:
                data = json.loads(text)
            except ValueError:
                print(text[:500], "\n")
                continue
            if name == "plan_trip":
                print(data["verdict"])
                for o in data["options"]:
                    ex = (o.get("exit") or {}).get("exit", "-")
                    print(f"  {o['option']}: door {o['arrive']}, slack {o['slack_min']} min, exit {ex}")
                print("  latest landing:", data.get("latest_landing"), "| notes:", data.get("line_notes"), "\n")
            elif name == "find_flights":
                for f in data["flights"]:
                    print(f"  {f['flight']} {f['airport']} {f['terminal']} usual {f['usual_landing']} "
                          f"-> door {f.get('door')}, slack {f.get('slack_min')}")
                print("  latest that works:", (data.get("latest_that_works") or {}).get("flight"), "\n")
            else:
                print(json.dumps(data, indent=1)[:600], "\n")


asyncio.run(main())
