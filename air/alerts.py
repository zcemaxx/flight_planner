"""Advisory waits at passport control. These never change flight eligibility."""
from datetime import timedelta, timezone
from math import ceil

import arrival_check as ac
import ground_plan as gp
from air import gulf_queue, hubs, registry, timetable

LONG_WAIT_MIN = 60


def _london(code, terminal, landing, gate, extra):
    # Match the taxi, deplaning and walk assumptions used in predict_pickup.
    cfg = registry.ENABLED[code]
    for term in ([registry.terminal(code, terminal)] if terminal else cfg["terminals"]):
        walk = gp.AIRSIDE.loc[(code, term)]
        minutes = cfg["taxi_min"] + extra + int(walk.deplane_min + walk.walk_to_border_min)
        at = (landing.astimezone(timezone.utc) + timedelta(minutes=minutes)).astimezone(landing.tzinfo)
        q = ac.queue_at(code, term, ac.DAYS[at.weekday()], at.hour * 60 + at.minute, gate)
        bypass = q.get("bypass", 0.0)
        _, shares, _ = ac.schedule(code, term, gate, ac.BORDER_LAG_MIN, bypass)
        yield q["wait_min"], shares[at.hour] == ac.FULL, at.isoformat(timespec="minutes"), term


def forecast(code, terminal, landing_local, egate=None, extra=0):
    """Use the scheduled landing, independent of deadline stress tests and fare rank."""
    if code not in gulf_queue.HALLS and code not in registry.ENABLED:
        return dict(status="unavailable", reason="No calibrated arrival profile for this airport")
    try:
        landing = timetable.local(landing_local, code)
        if code in gulf_queue.HALLS:
            terms = [hubs.terminal_code(code, terminal)] if terminal else hubs.HUBS[code][1]
            forecasts = []
            for term in terms:
                at = (landing.astimezone(timezone.utc) + timedelta(
                    minutes=gulf_queue.TAXI_MIN + gulf_queue.DEPLANE_MIN + extra
                    + hubs.HUBS[code][1][term])).astimezone(landing.tzinfo)
                q = gulf_queue.estimate(code, term, at, egate)
                forecasts.append((q["wait_min"], q["tier"] == "peak", q["border_local"], term))
            period = q["profile_dates"]
        else:
            forecasts = list(_london(code, terminal, landing, bool(egate), extra))
            period = ac.profile_period()
        low = min(x[0] for x in forecasts)
        high, _, at, term = max(forecasts, key=lambda item: item[0])
        peak = any(x[1] for x in forecasts)
        status = ("long" if low >= LONG_WAIT_MIN else "possible_long" if high >= LONG_WAIT_MIN
                  else "peak" if peak else "standard")
        # Keep the displayed range on the same side of the alert threshold as the model.
        def display(wait):
            return ceil(wait) if wait >= LONG_WAIT_MIN else min(ceil(wait), LONG_WAIT_MIN - 1)

        return dict(status=status, wait_min=display(low), wait_max=display(high), peak=peak,
                    border_local=at, terminal=term, terminal_confirmed=bool(terminal),
                    lane="eGate" if egate else "Staffed desk", assumed=egate is None,
                    source="Uncalibrated historical model", profile_dates=period)
    except (OSError, KeyError, ValueError, ac.QueueUnavailable, gulf_queue.QueueUnavailable):
        return dict(status="unavailable", reason="Terminal or queue profile unavailable")
