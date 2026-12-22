"""Offline checks for curated tables and generated airport profiles."""
from pathlib import Path
import json
import pandas as pd
from air.registry import ENABLED, capacities

ROOT = Path(__file__).resolve().parent
KEYS = {
    'arrivals_10min': 'airport terminal weekday slot',
    'hourly_profile': 'airport terminal weekday hour',
    'desk_share_by_origin': 'arrival_airport origin',
    'egate_countries': 'arrival_country passport_country',
    'flight_days': 'callsign airport',
    'hub_arrivals': 'callsign hub_icao',
    'hub_departures': 'callsign hub_icao',
    'long_haul_flights': 'callsign destination_icao',
    'seats_by_aircraft': 'typecode',
    'seats_by_airline': 'airline_icao typecode',
    'terminals': 'airport airline_icao',
    'split_routes': 'airport airline_icao origin_icao',
    'connecting_ratio': 'airport airline_icao origin_country period',
    'auh_flight_transfers': 'flight_number origin_icao',
    'auh_origin_channels': 'origin_icao',
    'airport_walk_times': 'airport terminal',
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def validate():
    tables = {}
    for name, key in KEYS.items():
        directory = 'ground' if name == 'airport_walk_times' else 'air'
        path = ROOT / directory / (name + '.csv')
        if name == 'hub_departures' and not path.exists():
            continue                    # written by the next  opensky_profile.py  run
        frame = pd.read_csv(path, encoding='utf-8-sig', dtype=str, keep_default_na=False)
        require(not frame.duplicated(key.split()).any(), f'Duplicate key in {name}')
        if name in ('long_haul_flights', 'hub_departures'):
            # one row per leg: flight number + origin + destination (rows without a flight number use the callsign)
            origin = frame['origin_icao'] if 'origin_icao' in frame else frame['hub_icao']
            leg = pd.DataFrame({'flight': frame.flight_number.where(frame.flight_number != '', frame.callsign),
                                'origin': origin, 'destination': frame.destination_icao})
            require(not leg.duplicated().any(), f'Same flight, origin and destination twice in {name}: '
                    + ', '.join(frame.loc[leg.duplicated(keep=False), 'callsign']))
        require(len(frame) or name in ('connecting_ratio', 'hub_departures'), f'Empty {name}')
        for col in ('desk_share', 'connect_share', 'departure_seen_share'):
            if col in frame:
                vals = frame.loc[frame[col] != '', col].astype(float)
                require(vals.between(0, 1).all(), f'Bad {name}.{col}')
        if 'seats' in frame:
            require((frame.loc[frame.seats != '', 'seats'].astype(float) >= 0).all(), name)
        if 'typical_arrival_local' in frame:
            require(frame.typical_arrival_local.str.fullmatch(r'(?:[01]?\d|2[0-3]):[0-5]\d').all(),
                    f'Invalid arrival time in {name}')
        tables[name] = frame
    from air import auh_mix
    auh_mix.shares(auh_mix.FLIGHTS, ('flight_number', 'origin_icao'), 'connect_share')
    auh_mix.shares(auh_mix.ORIGINS, ('origin_icao',), 'desk_share')
    require(set(tables['auh_flight_transfers'].origin_icao) <= set(tables['auh_origin_channels'].origin_icao),
            'Missing AUH origin channel assumption')
    walk = tables['airport_walk_times']
    valid = set(capacities('desks'))
    require(set(zip(walk.airport, walk.terminal)) == valid, 'Invalid terminal coverage')
    require((walk.deplane_min.astype(float) + walk.walk_to_border_min.astype(float) == 20).all(),
            'Update the 20-minute model lag when changing walk or deplane minutes')
    flights = tables['long_haul_flights']
    for row in flights.itertuples():
        airport = {c['icao']: k for k, c in ENABLED.items()}.get(row.destination_icao)
        if airport:
            require((airport, row.terminal) in valid, 'Wrong terminal for ' + row.callsign)
    for name, col, slots in [('hourly_profile','hour',range(24)), ('arrivals_10min','slot',range(0,1440,10))]:
        df = tables[name]
        require(set(zip(df.airport,df.terminal)) == valid, f'Invalid terminal in {name}')
        require(set(df.weekday) == set('Mon Tue Wed Thu Fri Sat Sun'.split()), name)
        require(df[col].astype(int).isin(slots).all() and len(df) == len(valid)*7*len(slots),
                f'Incomplete {name}')
        for queue in ('egate_pax','desk_pax'):
            require(df[queue].astype(float).between(0, 1e6).all(), f'Invalid {queue}')
    meta = json.loads((ROOT/'air/hourly_profile_meta.json').read_text())
    require(len(meta['days']) == 2, 'Expected a profile date range')
    return {k:len(v) for k,v in tables.items()}


if __name__ == '__main__':
    print(validate())
