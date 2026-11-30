"""Work out an issue day the daily job did not run, so the email's chart has earlier days.

  uv run python monitoring/backfill.py 2026-11-17

The day is evaluated with the current code on the archived products, as monitoring/run.py does
(CPC soil moisture of the day before the issue; every Lake Kyoga pass up to the issue day). It is
stored under private/monitoring/backfill/, apart from the operational record. The email draws the
backfilled days of the last two weeks (notify.RECENT_DAYS) on the chart, names them in the caption,
and leaves them out of the season table and the day counts; older ones are kept but not drawn.

One issue day per process: for a past issue the GloFAS wait runs from the process start
(run.PAST_ISSUE_WAIT, 3 h), so a long loop in one process would run out of time on its later days.
EWDS runs one request at a time per account, and the daily jobs share the account from 09:40 UTC:
run it after the day's job has finished, or start the last day before 06:40 UTC. A day with any
trigger not evaluated is not stored; run it again. GloFAS files are cached under
data/glofas/raw/forecast_monitoring/ (gitignored); delete them afterwards.
"""

from __future__ import annotations

import sys
from datetime import UTC, date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from monitoring import run as R


def main(day: str) -> None:
    issue = date.fromisoformat(day)
    if issue.month not in R.SEASON_MONTHS:
        raise SystemExit(f"{issue}: outside the October-December window")
    if issue >= datetime.now(UTC).date():
        raise SystemExit(f"{issue}: not over yet; the daily job evaluates the current day")
    if R.blob_exists(f"{R.OUT}/daily/{issue:%Y-%m-%d}.parquet"):
        raise SystemExit(f"{issue}: the daily job ran that day; nothing to fill in")
    out = R.evaluate_issue(issue, R.Inputs(), live=False)
    if out.met.isna().any():  # the chart would show the closest of fewer triggers, unmarked
        why = "; ".join(sorted({f"{r.zone}: {r.detail}" for r in out[out.met.isna()].itertuples()}))
        raise SystemExit(f"{issue}: not fully evaluated, not stored; run it again ({why})")
    s = R.zone_summary(out)
    R.write(out, R.BACKFILL)
    R.append(out, f"{R.BACKFILL}/season/{issue.year}.parquet")
    print(f"{issue}: " + ", ".join(f"{r.zone} {r.status}" for r in s.itertuples()))


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: backfill.py ISSUE_DAY  (one day per process)")
    main(sys.argv[1])
