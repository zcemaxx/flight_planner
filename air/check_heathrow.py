"""Run at repository root. Reports passenger-weighted queue estimates, not observations."""
import csv
from air import arrival_check as ac
from pathlib import Path

def check(terminal):
    args = ("LHR", terminal)
    bypass = ac.AIRSIDE_BYPASS.get((*args, "desk_pax"), 0.0)
    starts, net, _, rates, residuals = ac._week(*args, False, ac.BORDER_LAG_MIN, bypass)
    arrivals = [delta + rate * ac.SLOT_MIN for delta, rate in zip(net, rates)]
    hourly = [0.0] * 24
    for i, count in enumerate(arrivals):
        hourly[i * ac.SLOT_MIN // 60 % 24] += count
    peaks = sorted(range(24), key=hourly.__getitem__, reverse=True)[:3]
    total = passed = peak_total = peak_passed = 0.0
    for i, count in enumerate(arrivals):
        if count <= 0:
            continue
        peak = i * ac.SLOT_MIN // 60 % 24 in peaks
        for minute in range(ac.SLOT_MIN):
            offset = minute + 0.5
            ahead = max(0, starts[i] + net[i] * offset / ac.SLOT_MIN)
            within = ac.service_minutes(ahead, rates, i, offset) <= 90
            weight = count / ac.SLOT_MIN
            total += weight
            passed += weight * within
            if peak:
                peak_total += weight
                peak_passed += weight * within
    return (terminal, ac.DESKS[args], round(100 * passed / total, 2),
            round(100 * peak_passed / peak_total, 2), round(max(residuals), 2),
            'PASS' if passed >= .95 * total and max(residuals) <= 1e-6 else 'REVIEW')


if __name__ == '__main__':
    rows = [check(t) for t in ('T2', 'T3', 'T4', 'T5')]
    with open(Path(__file__).with_name('heathrow-results.csv'), 'w', newline='') as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(['Terminal','Effective desks','Overall within 90 (%)',
                         'Top three hours within 90 (%)','Max 04:00 residual','Overall check'])
        writer.writerows(rows)
    for row in rows:
        print(*row)
    raise SystemExit(int(any(row[-1] != 'PASS' for row in rows)))
