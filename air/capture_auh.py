"""Bounded local FR24 Light capture for the AUH reference week."""
import datetime as dt
import json
import time
from pathlib import Path

import requests
from dotenv import dotenv_values

CACHE = Path(__file__).resolve().parent / 'fr24_cache' / 'AUH_20261211'
END = '2026-12-17T19:59:59'
START = '2026-12-09T20:00:00'
LIMIT = 20


def capture(token):
    if not token:
        raise ValueError('Missing FR24 token')
    if not 0 <= (dt.datetime.now(dt.timezone.utc).date() - dt.date(2026, 12, 9)).days < 30:
        raise ValueError('Outside pricing window')
    CACHE.mkdir(parents=True, exist_ok=True)
    cursor, used = START, 0
    for path in sorted(CACHE.glob('page*.json')):
        page = json.loads(path.read_text())
        used += page['cost']
        cursor = page['next']
    failures = 0
    while cursor and used + LIMIT * 2 <= 4950:
        path = CACHE / f'page{len(list(CACHE.glob("page*.json"))):04d}.json'
        page = dict(cost=2*LIMIT, next=cursor, rows=[])
        with path.open('x') as out:
            json.dump(page, out)
        used += page['cost']
        r = requests.get('https://fr24api.flightradar24.com/api/flight-summary/light',
            params=dict(airports='inbound:AUH', categories='P', flight_datetime_from=cursor,
                        flight_datetime_to=END, limit=LIMIT, sort='asc'),
            headers={'Authorization':'Bearer '+token,'Accept':'application/json','Accept-Version':'v1'},
            allow_redirects=False, timeout=30)
        if r.status_code in (429, 500, 502, 503, 504) and failures < 2:
            failures += 1
            time.sleep(65)
            continue
        if r.status_code != 200:
            raise SystemExit(f'HTTP {r.status_code} reserved {used}')
        failures = 0
        rows = r.json()['data']
        times = [x['first_seen'][:19].replace(' ','T') for x in rows]
        print(len(rows), cursor, times[:1], times[-1:], used, flush=True)
        if times != sorted(times) or len(rows)>LIMIT or (times and not cursor<=times[0]<=times[-1]<=END):
            raise ValueError('Unexpected page order or range')
        nxt = times[-1] if len(rows)==LIMIT else None
        if nxt == cursor:
            raise ValueError('Stalled pagination')
        cost = max(1,len(rows)*2)
        used += cost-page['cost']
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps(dict(cost=cost,next=nxt,rows=rows)))
        tmp.replace(path)
        cursor = nxt
        if cursor:
            time.sleep(6.2)
    print('estimated credits including reserves',used,'remaining cursor',cursor)
    if cursor:
        raise SystemExit('Credit ceiling reached. No tables changed.')


if __name__ == '__main__':
    import sys
    capture((dotenv_values(sys.argv[1], interpolate=False).get('FR24_API_TOKEN') or '').strip().removeprefix('Bearer '))
    if len(sys.argv) == 3:
        from air.refresh_auh import refresh
        refresh(Path(sys.argv[2]))
