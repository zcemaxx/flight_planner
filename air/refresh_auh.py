"""Build a dated AUH reference week from cached Light and OpenSky records, offline."""
import csv
import json
import re
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from air import opensky_profile as op
from air.capture_auh import CACHE

ROOT = Path(__file__).resolve().parent
LOCAL = timezone(timedelta(hours=4))
BEGIN = datetime(2026, 12, 11, tzinfo=LOCAL)
END = BEGIN + timedelta(days=7)
DAYS = 'Mon Tue Wed Thu Fri Sat Sun'.split()
TABLES = ['hub_arrivals.csv', 'long_haul_flights.csv', 'global_flights_summary.csv']

def utc(text):
    return datetime.fromisoformat(text.replace('Z', '+00:00'))


def read(path):
    with path.open(encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))


def sky_records(folder):
    previous = op.CACHE_DIR
    try:
        op.CACHE_DIR = str(folder)
        mirrors, _ = op.mirror_records('OMAA')
    finally:
        op.CACHE_DIR = previous
    sky = {}
    for day in range(10, 18):
        for row in json.loads((folder / f'arrivals_OMAA_2026-12-{day}.json').read_text()):
            cs = (row['callsign'] or '').strip().upper()
            if (cs, row['lastSeen']) in mirrors or not op.is_passenger_flight(cs):
                continue
            t = datetime.fromtimestamp(row['lastSeen'], timezone.utc)
            sky[cs, t] = (row['icao24'].upper(), row['estDepartureAirport'] or '')
    return sky


def pages():
    captures = [json.loads(p.read_text()) for p in sorted(CACHE.glob('page*.json'))]
    flights = {x['fr24_id']: x for p in captures for x in p['rows']}
    return captures, list(flights.values())


def match_sky(flights, sky):
    # Match by transponder or callsign around the same physical movement.
    pairs = []
    index = defaultdict(list)
    for cs, t in sky:
        index[cs].append((cs, t))
        index[sky[cs, t][0]].append((cs, t))
    for x in flights:
        stamp = utc(x['datetime_landed'] or x['last_seen'])
        for k in set(index[x['callsign']] + index[x['hex']]):
            gap = abs((k[1] - stamp).total_seconds())
            if gap <= 5400 and (x['hex'] == sky[k][0] or k[0] == x['callsign']):
                pairs.append((gap, k, x['fr24_id']))
    matches, used = {}, set()
    for _, k, fid in sorted(pairs):
        if fid not in matches and k not in used:
            matches[fid] = k
            used.add(k)
    return matches, [k for k in sky if BEGIN <= k[1] < END and k not in used]


def events(flights, sky):
    matches, unmatched = match_sky(flights, sky)
    times = [utc(x['datetime_landed']) - matches[x['fr24_id']][1] for x in flights
             if x['datetime_landed'] and x['fr24_id'] in matches]
    sky_offset = statistics.median(times)
    tail = statistics.median(utc(x['last_seen']) - utc(x['datetime_landed'])
                             for x in flights if x['datetime_landed'])
    print('Matched OpenSky',len(times),'median corrections',sky_offset,-tail)
    routes = defaultdict(set)
    prior = {x['callsign']: (x['flight_number'], x['origin_icao'])
             for x in read(CACHE / TABLES[1]) if x['destination_icao'] == 'OMAA'}
    durations = defaultdict(list)
    for x in flights:
        if x['dest_icao_actual'] != 'OMAA':
            continue
        if x['flight'] and x['orig_icao']:
            routes[x['callsign']].add((x['flight'], x['orig_icao']))
            if x['datetime_landed'] and x['datetime_takeoff']:
                duration = utc(x['datetime_landed']) - utc(x['datetime_takeoff'])
                durations[x['flight'], x['orig_icao']].append(duration)
    result = []
    for x in flights:
        if x['dest_icao_actual'] != 'OMAA' or not x['flight_ended'] or x['orig_icao']=='OMAA':
            continue
        cs = x['callsign']
        k = matches.get(x['fr24_id'])
        samples = durations[x['flight'], x['orig_icao']]
        if x['datetime_landed']:
            t, basis = utc(x['datetime_landed']), 'FR24 landing'
        elif k:
            t, basis = k[1] + sky_offset, 'OpenSky last seen estimate'
        elif x['datetime_takeoff'] and len(samples) >= 2:
            t = utc(x['datetime_takeoff']) + statistics.median(samples)
            basis = 'FR24 takeoff + service median estimate'
        else:
            t, basis = utc(x['last_seen']) - tail, 'FR24 last seen estimate'
        if not x['datetime_landed']:
            t = (t + timedelta(seconds=30)).replace(second=0, microsecond=0)
        if not x['datetime_landed'] and min(abs(t-BEGIN), abs(t-END)) <= timedelta(minutes=45):
            print('Check boundary', x['flight'], x['last_seen'], t.astimezone(LOCAL))
        if not BEGIN <= t < END:
            continue
        flight, origin = x['flight'], x['orig_icao']
        inferred = ''
        if len(routes[cs]) == 1 or (not routes[cs] and cs in prior):
            number, airport = next(iter(routes[cs])) if routes[cs] else prior[cs]
            if (not flight or flight == number) and (not origin or origin == airport):
                if not flight or not origin:
                    inferred = 'FR24 same callsign' if routes[cs] else 'prior route table'
                flight, origin = number, airport
        operator = x['operating_as']
        if not operator:
            peers = {y['operating_as'] for y in flights if y['callsign'] == cs
                     and y['orig_icao'] == origin and y['operating_as']}
            if len(peers) == 1:
                operator = peers.pop()
                inferred = (inferred + '; operator from FR24 same callsign and origin').strip('; ')
        result.append(dict(arrival_utc=t.isoformat().replace('+00:00','Z'),
            arrival_local=t.astimezone(LOCAL).isoformat(), time_basis=basis,
            flight_number=flight or '', callsign=cs or '', origin_icao=origin or '',
            destination_icao='OMAA', operating_airline=operator or '',
            typecode=x['type'] or '', source='FR24 Light + OpenSky' if k else 'FR24 Light',
            fr24_id=x['fr24_id'], datetime_landed=x['datetime_landed'] or '',
            last_seen_utc=x['last_seen'], opensky_last_seen_utc=k[1].isoformat() if k else '',
            datetime_takeoff=x['datetime_takeoff'] or '', metadata_inferred=inferred))
    return sorted(result, key=lambda r:(r['arrival_utc'], r['fr24_id'])), unmatched

def mode(values):
    return Counter(values).most_common(1)[0][0]


def aggregate(events, baseline):
    hubs, legs, summary = baseline
    groups = defaultdict(list)
    numbers = defaultdict(Counter)
    for x in events:
        if x['flight_number']:
            numbers[x['callsign'], x['origin_icao']][x['flight_number']] += 1
    for x in events:
        # Wet leases can alternate carrier prefixes on a single service.
        options = numbers[x['callsign'], x['origin_icao']]
        number = x['flight_number']
        if len(options) > 1 and len({re.sub(r'^[A-Z]{3}(?=\d)|^.{2}', '', n) for n in options}) == 1:
            number = max(options, key=lambda n: (options[n], n != x['callsign']))
        x['profile_flight'] = number
        # FR24 uses HESG for Sohag (HMB). The bundled airport directory still uses HEMK.
        origin = {'HESG': 'HEMK'}.get(x['origin_icao'], x['origin_icao'])
        groups[number or x['callsign'], origin].append(x)
    models = defaultdict(Counter)
    for r in legs:
        if r['aircraft']:
            models[r['typecode']][r['aircraft']] += 1
    seen = {}
    observed = {}
    by_origin = defaultdict(list)
    for (service, origin), group in sorted(groups.items(), key=lambda g: -len(g[1])):
        # The weekly tables use one key per service. Preserve all radio callsigns in the event log.
        candidates = Counter(x['callsign'] for x in group)
        cs = next((k for k, _ in candidates.most_common() if k and k not in seen), None)
        if not cs:
            # BS349 reaches AUH from two origins. Use a qualified join key only
            # in the profile tables, never overwrite a radio callsign in the log.
            cs = f'{mode(candidates.elements())}@{origin}'
            if cs in seen or not origin:
                raise ValueError(('Ambiguous callsign', service, origin, candidates))
        for x in group:
            x['profile_callsign'] = cs
        clocks = [datetime.fromisoformat(x['arrival_local']) for x in group]
        m = op._usual_minute([t.hour * 60 + t.minute for t in clocks])
        typical = f'{m//60:02d}:{m%60:02d}'
        seen[cs] = dict(callsign=cs,hub_icao='OMAA',origin_icao=origin,landings=len(group),
                        days_seen=' '.join(DAYS[d] for d in sorted({t.weekday() for t in clocks})),
                        typical_arrival_local=typical, delay_samples=0)
        if not origin:
            continue
        types = Counter(x['typecode'] for x in group)
        aircraft = mode(types.elements())
        airline = mode(x['operating_airline'] for x in group)
        distance = op.distance_km(origin,'OMAA')
        details = ', '.join(f'{a} {n}/{len(group)}' for a,n in types.most_common())
        estimated = sum(not x['datetime_landed'] for x in group)
        notes = f'{op.route_label(origin,"OMAA")}; aircraft seen: {details}'
        if '@' in cs:
            notes += '; profile key includes origin, radio callsign ' + cs.split('@')[0]
        if estimated:
            notes += f'; {estimated} estimated arrival time(s)'
        if any(x['metadata_inferred'] for x in group):
            notes += '; includes inferred route metadata'
        sources = 'FR24 Light' + (' + OpenSky' if any(x['opensky_last_seen_utc'] for x in group) else '')
        row = dict(callsign=cs,flight_number=group[0]['profile_flight'],airline_icao=airline,
                   origin_icao=origin,destination_icao='OMAA',distance_km=round(distance) if distance else '',
                   typical_arrival_local=typical,terminal='A',typecode=aircraft,
                   aircraft=models[aircraft].most_common(1)[0][0] if models[aircraft] else '',
                   flights_per_week=len(group),source=sources,accessed='2026/12/22',notes=notes)
        observed[cs] = row
        by_origin[op.iata_code(origin)].append(row)

    # Preserve prior catalogue entries outside this week without counting them as arrivals.
    retained = [r for r in legs if r['destination_icao'] == 'OMAA' and r['callsign'] not in seen
                and (r['flight_number'] or r['callsign'], r['origin_icao']) not in groups]
    print('Prior routes outside sample',len(retained))
    updated = {}
    old = {r['Hub']: r for r in summary if r['To']=='AUH'}
    for airport, rows in by_origin.items():
        prev = old.get(airport,{})
        calls = sorted(r['callsign'] for r in rows)
        nums = sorted({r['flight_number'] for r in rows if r['flight_number']})
        total = sum(r['flights_per_week'] for r in rows)
        freq = '; '.join(f"{r['flight_number']}={r['flights_per_week']}" for r in rows if r['flight_number'])
        # Do not populate departure weekdays from arrival dates.
        row = dict(prev) if int(prev.get('Departure records') or 0) else {}
        row.update({'Hub':airport, 'To':'AUH','Record type':'Route','City':'Abu Dhabi','Country':'AE',
            'Destination airport':'Zayed International Airport','Flights per week':total,
            'Flight numbers':', '.join(nums),'Distinct numbered services':len(nums),
            'Weekly basis':'AUH local arrivals 11-17 Dec 2026 incl. estimated times',
            'Git flights per week by flight number':freq, 'Git source rows':len(rows),
            'Git distance km':rows[0]['distance_km'], 'Git callsigns':', '.join(calls),
            'Arrival profile callsigns':' | '.join(calls),'Arrival records':len(calls),
            'FR24 flight numbers':', '.join(nums),
            'Sources':'FR24 Light' + (' + OpenSky' if any('OpenSky' in r['source'] for r in rows)
                                      or row.get('OpenSky departure services') else ''),
            'Review notes':' '.join(['Arrival frequencies only.'] +
                                    [r['notes'] for r in rows if 'inferred' in r['notes']])})
        row.setdefault('Departure records',0)
        row.setdefault('Coverage','11-17 Dec 2026 AUH arrivals')
        row.setdefault('Weekday basis','Unknown')
        updated[airport] = row
    for airport in old.keys() - updated.keys():
        row = old[airport].copy()
        row.update({'Arrival records':0,'Arrival profile callsigns':'',
                    'Review notes':'Outside AUH arrival sample 11-17 Dec 2026. '+row['Review notes']})
        updated[airport] = row

    return [sorted(seen.values(),key=lambda r:r['callsign']),
            sorted([*observed.values(), *retained],key=lambda r:r['callsign']),
            sorted(updated.values(),key=lambda r:r['Hub'])]

def encode(rows, fields):
    import io
    buf = io.StringIO(newline='')
    writer = csv.DictWriter(buf, fieldnames=fields)
    writer.writerows(rows)
    return buf.getvalue().encode('utf-8')


def output(table, previous, new, key, target):
    # Preserve every other airport's original bytes, including Excel quoting and BOM.
    lines = (CACHE / table).read_bytes().splitlines(keepends=True)
    if len(lines) != len(previous)+1:
        raise ValueError('Unexpected multiline CSV')
    replacements = {r[key]:r for r in new}
    if len(replacements) != len(new):
        raise ValueError('Duplicate keys in ' + table)
    buf = [lines[0]]
    fields = list(previous[0])
    for raw, r in zip(lines[1:],previous):
        if not target(r):
            buf.append(raw)
        elif r[key] in replacements:
            buf.append(encode([replacements.pop(r[key])], fields))
    buf.append(encode(replacements.values(),fields))
    return b''.join(buf)


def refresh(folder):
    captures, flights = pages()
    if not captures or captures[-1]['next'] is not None:
        raise ValueError('Capture incomplete. No tables changed.')
    for name in TABLES:
        if not (CACHE / name).exists():
            with (CACHE / name).open('xb') as backup:
                backup.write((ROOT / name).read_bytes())
    baseline = [read(CACHE / name) for name in TABLES]
    sky = sky_records(folder)
    rows, unmatched = events(flights, sky)
    by_day = Counter(x['arrival_local'][:10] for x in rows)
    if len(by_day) != 7 or len(rows) != len({r['fr24_id'] for r in rows}):
        raise ValueError('Missing day or duplicate event')
    if not all(r['typecode'] and r['operating_airline'] and r['fr24_id'] for r in rows):
        raise ValueError('Missing event metadata')
    grouped = aggregate(rows, baseline)
    if sum(r['landings'] for r in grouped[0]) != len(rows):
        raise ValueError('Landing count mismatch')
    legs = [(r['flight_number'] or r['callsign'],r['origin_icao']) for r in grouped[1]]
    if len(legs) != len(set(legs)):
        raise ValueError('Duplicate flight legs')
    filters = [lambda r:r['hub_icao']=='OMAA',lambda r:r['destination_icao']=='OMAA',lambda r:r['To']=='AUH']
    outputs = {}
    for name, old, new, key, target in zip(TABLES, baseline, grouped, ('callsign','callsign','Hub'),filters):
        result = output(name, old, new, key, target)
        if (ROOT/name).read_bytes() not in ((CACHE/name).read_bytes(),result):
            raise ValueError('Local changes detected in '+name)
        outputs[ROOT/name] = result
        print(name, sum(map(target,old)), '->', len(new))
    outputs[ROOT/'auh_landing_events.csv'] = (','.join(rows[0])+'\r\n').encode() + encode(rows, list(rows[0]))
    # Keep unmatched sightings for audit. Do not count cargo, mirrors or ambiguous tracks as passengers.
    (CACHE/'unmatched.json').write_text(json.dumps([
        dict(callsign=k[0],last_seen=k[1].isoformat(),origin=sky[k][1],hex=sky[k][0]) for k in unmatched]))
    for dest, content in outputs.items():
        tmp = CACHE / (dest.name+'.new')
        tmp.write_bytes(content)
    for dest in outputs:
        (CACHE / (dest.name+'.new')).replace(dest)
    print(by_day, Counter(r['time_basis'] for r in rows), 'unmatched',len(unmatched))


if __name__ == '__main__':
    import sys
    refresh(Path(sys.argv[1]))
