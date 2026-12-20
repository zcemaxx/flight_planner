"""Build a private snapshot on the Render host, away from the serving data."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hmac
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading

from starlette.responses import JSONResponse

ROOT = Path(__file__).parent
FILES = ("hourly_profile.csv", "hourly_profile_meta.json", "flight_days.csv", "arrivals_10min.csv",
         "hub_arrivals.csv", "hub_departures.csv", "history.csv")
_worker = ThreadPoolExecutor(max_workers=1)
_lock = threading.Lock()
_current = None
_day = None


def build():
    with TemporaryDirectory() as folder:
        stage = Path(folder)
        shutil.copytree(ROOT / "air", stage / "air",
                        ignore=shutil.ignore_patterns("opensky_cache", "__pycache__", ".env"))
        shutil.copytree(ROOT / "ground", stage / "ground",
                        ignore=shutil.ignore_patterns("tfl_cache", "__pycache__", ".env"))
        shutil.copy(ROOT / "validate_data.py", stage)
        shutil.copy(ROOT / "usage.py", stage)
        subprocess.run([sys.executable, "-c",
            "from air import opensky_profile as op, history; import validate_data; "
            "op.build_profile(); validate_data.validate(); history.write_snapshot(history.ROOT)"],
            cwd=stage, env={**os.environ, "USAGE_DB": str(Path(os.getenv("USAGE_DB", "usage.sqlite3")).resolve())},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2400, check=True)
        return {name: (stage / "air" / name).read_text(encoding="utf-8") for name in FILES}


async def handle(request):
    global _current, _day
    token = os.getenv("REFRESH_TOKEN")
    if not token or os.getenv("OPENSKY_LICENSED") != "true":
        return JSONResponse({"source": "refresh", "reason": "disabled"}, status_code=403)
    if not hmac.compare_digest(request.headers.get("authorization", "").encode(), f"Bearer {token}".encode()):
        return JSONResponse({"source": "access", "reason": "refresh token required"}, status_code=401)
    day = datetime.now(timezone.utc).date()
    with _lock:
        if _current is None or (_day != day and _current.done()):
            _day, _current = day, _worker.submit(build)
        job = _current
    if not job.done():
        return JSONResponse({"status": "building"}, status_code=202)
    if job.exception():
        return JSONResponse({"source": "OpenSky", "reason": "profile refresh failed"}, status_code=502)
    return await asyncio.to_thread(JSONResponse, job.result(), headers={"Cache-Control": "no-store"})


def receive():
    """GitHub Actions runs only this client and has no provider API keys."""
    import time
    import requests
    if os.environ.get("PRIVATE_REPOSITORY") != "true":
        raise SystemExit("Refusing to export licensed data to a public repository")
    for _ in range(175):
        r = requests.post("https://flight-planner-pf5y.onrender.com/internal/refresh",
                          headers={"Authorization": "Bearer " + os.environ["REFRESH_TOKEN"]},
                          timeout=80, allow_redirects=False)
        if r.status_code == 202:
            time.sleep(15)
            continue
        if r.status_code != 200 or set(r.json()) != set(FILES):
            raise SystemExit("Private refresh failed")
        data = r.json()
        for name in FILES:
            (ROOT / "air" / name).write_text(data[name], encoding="utf-8")
        return
    raise SystemExit("Private refresh timed out")


if __name__ == "__main__":
    receive()
