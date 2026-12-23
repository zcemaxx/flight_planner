"""Validate the portable plugin and build its private distribution archive."""
import json
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile, ZIP_DEFLATED

import yaml

ROOT = Path(__file__).parent
PLUGIN = ROOT / "triplanner"
FILES = {"plugin.json", "mcp.json", "skills/triplanner/SKILL.md", "assets/day.svg", "assets/night.svg"}


def build():
    assert {p.relative_to(PLUGIN).as_posix() for p in PLUGIN.rglob("*") if p.is_file()} == FILES
    assert not any(p.is_symlink() for p in PLUGIN.rglob("*"))
    target = ROOT / "dist" / "triplanner.zip"
    target.parent.mkdir(exist_ok=True)
    with ZipFile(target, "w", ZIP_DEFLATED) as archive:
        for name in sorted(FILES):
            archive.write(PLUGIN / name, name)
    with ZipFile(target) as archive:
        assert set(archive.namelist()) == FILES and archive.testzip() is None
        plugin = json.loads(archive.read("plugin.json"))
        mcp = json.loads(archive.read("mcp.json"))
        for name, obj in (("plugin", plugin), ("mcp", mcp)):
            assert obj["$schema"] == f"https://agent-plugins.org/schemas/1.0.0/{name}.schema.json"
        ui = plugin["extensions"]["com.openai"]["interface"]
        assert len(ui["shortDescription"]) <= 30 and ui["category"] == "Travel"
        for key in ("logo", "logoDark", "composerIcon", "composerIconDark"):
            svg = ElementTree.fromstring(archive.read(ui[key].removeprefix("./")))
            assert int(svg.get("width")) == int(svg.get("height")) >= 48
        server = mcp["mcpServers"]["triplanner"]
        assert server["url"] == "https://flight-planner-pf5y.onrender.com/mcp"
        assert server["type"] == "streamable-http"
        assert server["extensions"]["com.openai"]["auth"] == {"type": "none"}
        assert "headers" not in server
        start, header, body = archive.read("skills/triplanner/SKILL.md").decode().split("---", 2)
        meta = yaml.safe_load(header)
        assert not start and meta["name"] == plugin["name"] == PLUGIN.name
        assert isinstance(meta["description"], str) and meta["description"]
        for tool in ("find_flights", "check_search_coverage", "check_passport", "flight_info", "line_status",
                     "predict_pickup", "plan_trip", "compare_itineraries", "check_hotel_arrival",
                     "show_traveller_form"):
            assert tool in body, f"Missing tool in skill: {tool}"
        print(target, plugin["version"], archive.namelist())


if __name__ == "__main__":
    build()
