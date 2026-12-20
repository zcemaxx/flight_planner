"""Airport configuration is immutable for one deployed revision."""
import json
from pathlib import Path
from zoneinfo import ZoneInfo


def load(folder):
    airports = {}
    for path in sorted(folder.glob("*.json")):
        config = json.loads(path.read_text(encoding="utf-8"))
        code = config["iata"]
        if code != path.stem or len(code) != 3 or code in airports:
            raise ValueError(f"Invalid airport file {path.name}")
        if config["enabled"] is not True:
            continue
        ZoneInfo(config["timezone"])
        if not config["terminals"] or not config["lines"]:
            raise ValueError(f"Incomplete airport file {path.name}")
        airports[code] = config
    return airports


ENABLED = load(Path(__file__).with_name("airports"))


class Uncovered(ValueError):
    pass


def resolve(value):
    name = value.strip().upper()
    for code, config in ENABLED.items():
        if name in (code, config["name"].upper(), config["icao"]):
            return code
    raise Uncovered("not covered yet")


def terminal(code, value):
    name = value.upper().replace("TERMINAL", "").strip()
    for key, item in ENABLED[code]["terminals"].items():
        if name in (key, key.removeprefix("T"), item.get("alias", key).upper()):
            return key
    raise ValueError(f"Supply a terminal at {code} from {list(ENABLED[code]['terminals'])}")


def capacities(field):
    return {(ap, term): spec[field] for ap, config in ENABLED.items()
            for term, spec in config["terminals"].items()}
