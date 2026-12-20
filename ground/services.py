"""TfL status lookup and disruption matching across modes."""
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
import tfl_api as tfl

ATTRIBUTION = ("Powered by TfL Open Data. Contains OS data © Crown copyright and database rights 2016. "
               "Geomni UK Map data © and database rights 2019.")


def identifier(name):
    clean = re.sub(r"\s+line$", "", name.strip().lower()).replace(" & ", "-")
    clean = re.sub(r"\s+", "-", clean)
    if not re.fullmatch("[a-z0-9-]{1,80}", clean):
        raise ValueError("Supply a TfL line name or identifier")
    return clean


def reports(lines, day=None, modes=None):
    today = datetime.now(ZoneInfo("Europe/London")).date()
    if day and isinstance(day, str):
        day = date.fromisoformat(day)
    dates = {}
    if day and day != today:
        dates = dict(start=day.isoformat(), end=(day + timedelta(days=1)).isoformat())
    tasks = [([identifier(name)], None, name) for name in dict.fromkeys(lines)]
    if modes:
        tasks.append((None, [identifier(m) for m in modes], ", ".join(modes)))
    if len(tasks) > 30 or (modes and len(modes) > 24):
        raise ValueError("Too many lines or modes")
    entries, errors, avoid = [], [], set()
    for ids, mode_ids, name in tasks:
        try:
            rows = tfl.line_status(ids, modes=mode_ids, **dates)
            if not rows:
                raise tfl.TfLError(404, "", "")
            for row in rows:
                lid = row.get("id") or identifier(row.get("name") or name)
                for status in row.get("lineStatuses", []):
                    label = status.get("statusSeverityDescription")
                    if not label:
                        continue
                    disrupted = label.lower() not in ("good service", "no issues", "special service")
                    if disrupted:
                        avoid.add(lid)
                    entries.append(dict(line=row.get("name", name), id=lid, status=label,
                                        reason=status.get("reason"), disrupted=disrupted))
        except tfl.TfLError as exc:
            error = dict(source="TfL", reason=f"{name} status unavailable ({exc.status})")
            errors.append(error)
            entries.append(dict(line=name, status=error["reason"]))
    return dict(source="TfL", date=str(day or "now"), lines=entries, avoid_lines=sorted(avoid),
                errors=errors, attribution=ATTRIBUTION)


def line_ids(journey):
    ids = set()
    for leg in journey["legs"]:
        for route in leg.get("routeOptions") or []:
            lid = (route.get("lineIdentifier") or {}).get("id")
            if lid:
                ids.add(lid.lower())
            elif route.get("name"):
                try:
                    ids.add(identifier(route["name"]))
                except ValueError:
                    pass
    return ids
