"""Single Render instance. SQLite counters survive restarts on a persistent disk."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import os
import sqlite3

tester = ContextVar("tester", default="")
cost = ContextVar("cost", default=0)
LIMIT = "live data limit reached today"
PAID_AUTH_REQUIRED = "Authorisation required for a new paid FR24 request. Use a supplied landing time for free planning."


class SourceError(Exception):
    def __init__(self, source, reason):
        self.source = source
        self.reason = reason
        super().__init__(reason)


@contextmanager
def transaction():
    db = sqlite3.connect(os.getenv("USAGE_DB", "usage.sqlite3"), timeout=10)
    try:
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS daily(day TEXT, source TEXT, calls INTEGER, "
                       "errors INTEGER, credits INTEGER, PRIMARY KEY(day,source))")
            db.execute("CREATE TABLE IF NOT EXISTS quotas(day TEXT, tester TEXT, calls INTEGER, "
                       "PRIMARY KEY(day,tester))")
            db.execute("BEGIN IMMEDIATE")
            yield db
    finally:
        db.close()


def today():
    return datetime.now(timezone.utc).date().isoformat()


def record(source, *, calls=1, errors=0, credits=0, day=None):
    with transaction() as db:
        db.execute("INSERT INTO daily VALUES(?,?,?,?,?) ON CONFLICT(day,source) DO UPDATE SET "
                   "calls=calls+excluded.calls, errors=errors+excluded.errors, credits=credits+excluded.credits",
                   (day or today(), source, calls, int(errors), credits))
    cost.set(cost.get() + credits)


def reserve():
    """Fail closed before every billable request, including a second status query."""
    day, who = today(), tester.get()
    if not who:
        raise SourceError("FR24", PAID_AUTH_REQUIRED)
    with transaction() as db:
        total, personal = db.execute("SELECT coalesce(sum(calls),0), "
            "coalesce(sum(case when tester=? then calls end),0) FROM quotas WHERE day=?", (who, day)).fetchone()
        if total >= int(os.getenv("FR24_DAILY_CAP", "0")) or personal >= int(os.getenv("PER_TOKEN_DAILY_CAP", "0")):
            raise SourceError("FR24", LIMIT)
        db.execute("DELETE FROM quotas WHERE day < ?", (day,))
        db.execute("INSERT INTO quotas VALUES(?,?,1) ON CONFLICT(day,tester) DO UPDATE SET calls=calls+1",
                   (day, who))
    return day


if __name__ == "__main__":
    with transaction() as db:
        print("UTC date | source | calls | errors | credits")
        for row in db.execute("SELECT * FROM daily ORDER BY day DESC, source"):
            print(*row, sep=" | ")
