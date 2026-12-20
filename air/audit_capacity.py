"""Export hourly model assumptions and residuals for each airport queue."""
import csv
from air import arrival_check as ac
from pathlib import Path

def audit():
    for airport, terminal in ac.DESKS:
        for gates in (False, True):
            column = "egate_pax" if gates else "desk_pax"
            bypass = ac.AIRSIDE_BYPASS.get((airport, terminal, column), 0.0)
            args = (airport, terminal, gates, ac.BORDER_LAG_MIN, bypass)
            counts, shares, maximum = ac.schedule(*args)
            load = sum(counts) * (1 - bypass) / (sum(shares) * len(ac.DAYS) * maximum)
            try:
                residuals = ac._week(*args)[4]
                issues = [f"{day} {value:.1f}" for day, value in zip(ac.DAYS, residuals) if value > 1e-6]
                status = "Check residuals at next reset " + " ".join(issues) if issues else "OK"
            except ac.QueueUnavailable as exc:
                status = str(exc)
            yield [airport, terminal, "eGate" if gates else "desks", maximum,
                   f"{load:.1%}", status, *[f"{s:.0%}" for s in shares]]


if __name__ == "__main__":
    with open(Path(__file__).with_name("capacity.csv"), "w", newline="", encoding="utf-8") as output:
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(["Airport", "Terminal", "Queue", "Assumed maximum passengers per hour",
                         "Weekly load", "Status", *[f"{h:02}:00" for h in range(24)]])
        for row in audit():
            print(*row[:6])
            writer.writerow(row)
