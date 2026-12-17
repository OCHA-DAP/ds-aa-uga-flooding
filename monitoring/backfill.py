"""Work out readings the daily job could not, so the email's chart has them: a whole issue day the
job did not run, or, on a day it ran, the triggers it could not evaluate (most often GloFAS, when
EWDS delivered the issue late or with members missing).

  uv run python monitoring/backfill.py 2026-11-17

The day is evaluated with the current code on the archived products, as monitoring/run.py does
(CPC soil moisture of the day before the issue; every Lake Kyoga pass up to the issue day). It is
stored under private/monitoring/backfill/, apart from the operational record. On a day the job ran,
only the triggers the record has not evaluated are stored; every reading the job made that day
stays as it is. The email's chart and season table count them with the record (notify.with_later), so
both cover the season since 1 October; the email does not say which readings were calculated later.

The daily job fills its own gaps (fill_recent_gaps): just before the day's email, for at most
PRE_EMAIL_FILL_MINUTES (default 15), it tries once per earlier issue day of the season that still
has a trigger not evaluated, so that email has them; if the cap cut it short, it tries what is
left again after the email, so the next day's chart has it. GloFAS is not asked for an issue later than the last one the EWDS form lists for v4.0:
EWDS would serve v5 for it (run.check_v4), which is not used.

One issue day per process: for a past issue the GloFAS wait runs from the process start
(run.PAST_ISSUE_WAIT, 3 h), so a long loop in one process would run out of time on its later days
(fill_recent_gaps gives each day its own wait instead). EWDS runs one request at a time per
account, and the daily jobs share the account from 09:40 UTC: run it after the day's job has
finished, or start the last day before 06:40 UTC. A day the job did not run is stored only with
every trigger evaluated, and a trigger of a day it ran only with every place evaluated; run it
again. GloFAS files are cached under data/glofas/raw/forecast_monitoring/ (gitignored); delete them
afterwards.
"""

from __future__ import annotations

import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import ocha_stratus as stratus
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from monitoring import run as R

KEY = ["zone", "trigger"]
# GloFAS request areas a fill uses: EWDS serves a cached partial issue back to any area it has
# already seen (run.glofas_request), and the daily job's own retries on the issue day take nudges
# 0 to ~23 (every 15 min, 10:00 to 15:45 UTC). A fill takes 30-49, moving with the hours since the
# issue, so a day tried again later asks for an area it has not asked for in the last 20 hours.
FILL_NUDGE, FILL_NUDGES = 30, 20
FILL_WAIT = timedelta(minutes=20)  # per day: a stalled EWDS request must not hold the job
# The daily task's timeout is 8 h from its start (databricks.yml timeout_seconds 28800); run.py is
# imported a few minutes in (cluster setup). Stop starting days, and give up on a GloFAS request,
# 7 h after the import: about 50 min before the timeout for the last day's other sources.
JOB_BUDGET = timedelta(hours=7)


def _in(rows: pd.DataFrame, keys: pd.DataFrame) -> pd.Series:
    """Which of `rows` have a (zone, trigger) found in `keys`."""
    idx = pd.MultiIndex.from_frame(keys[KEY].drop_duplicates())
    return pd.Series(rows.set_index(KEY).index.isin(idx), index=rows.index)


def gaps(record: pd.DataFrame) -> set[tuple[str, str]]:
    """(zone, trigger) with any place not evaluated in a day's rows."""
    return set(map(tuple, record.loc[record.met.isna(), KEY].drop_duplicates().to_numpy()))


def complete(rows: pd.DataFrame) -> pd.DataFrame:
    """The triggers in `rows` evaluated at every place."""
    return rows[~_in(rows, rows[rows.met.isna()])]


def store(rows: pd.DataFrame) -> pd.DataFrame:
    """Add one day's filled triggers to what backfill/ holds for that day (a trigger filled again
    replaces its rows) and write the day file and the season file. Returns the day's rows."""
    issue = pd.Timestamp(rows.issue_date.iloc[0])
    blob = f"{R.BACKFILL}/daily/{issue:%Y-%m-%d}.parquet"
    if R.blob_exists(blob):
        old = stratus.load_parquet_from_blob(blob, stage="dev")
        rows = pd.concat([old[~_in(old, rows)], rows], ignore_index=True)
    R.write(rows, R.BACKFILL)
    R.append(rows, f"{R.BACKFILL}/season/{issue.year}.parquet")
    return rows


def todo(record: pd.DataFrame, inp, filled=frozenset(), skip=frozenset()) -> set[tuple[str, str]]:
    """The (zone, trigger) of a day's record still to fill: not evaluated, not in `filled`, and
    not made by a part of evaluate_issue in `skip` (run.PARTS)."""
    return {k for k in gaps(record) - set(filled) if R.part_of(*k, inp) not in skip}


def fill_gaps(
    issue: date,
    inp,
    record: pd.DataFrame,
    filled: set[tuple[str, str]] = frozenset(),
    deadline: datetime | None = None,
    skip: set[str] = frozenset(),
) -> pd.DataFrame | None:
    """On a day the job ran: evaluate the triggers `record` (that day's rows) has not evaluated,
    except those in `filled` or made by a part in `skip`, reading only their own sources, and
    store the ones now evaluated at every place. Returns the stored rows, or None when there is
    nothing to fill or nothing came through."""
    keys = todo(record, inp, filled, skip)
    if not keys:
        return None
    need = {R.part_of(*k, inp) for k in keys}
    if "glofas" in need:  # never an area this issue was asked for before (FILL_NUDGE)
        since = datetime.now(UTC) - datetime(issue.year, issue.month, issue.day, tzinfo=UTC)
        k = FILL_NUDGE + int(since / timedelta(hours=1)) % FILL_NUDGES
        R._NUDGE[issue] = max(R._NUDGE.get(issue, 0), k)
    out = R.evaluate_issue(issue, inp, live=False, gl_deadline=deadline, need=need)
    want = pd.Series(
        [k in keys for k in zip(out.zone, out.trigger, strict=True)], index=out.index, dtype=bool
    )
    rows = complete(out[want])
    if rows.empty:
        left = out[want & out.met.isna()]
        why = "; ".join(sorted({f"{r.zone}: {r.detail}" for r in left.itertuples()}))
        print(f"{issue}: still not evaluated ({why})")
        return None
    store(rows)
    names = ", ".join(sorted({f"{z} / {t}" for z, t in zip(rows.zone, rows.trigger, strict=True)}))
    print(f"{issue}: filled {names}")
    return rows


def fill_recent_gaps(
    season: pd.DataFrame,
    inp,
    today: date | None = None,
    until: datetime | None = None,
    only: set[str] | None = None,
) -> list[date]:
    """For the daily job, before its email: one try per earlier issue day of the season whose
    record (`season`) has a trigger not evaluated and not yet filled, newest first; with `only`
    (a subset of run.PARTS), only the triggers those parts make. No day is started, and no
    GloFAS request waits, past `until` (the daily job's cap) or JOB_BUDGET; a day's other
    sources have no deadline of their own. The job tries what is left again after its email.
    GloFAS is
    asked for only up to the last issue the EWDS form lists for v4.0 (run.v4_archived_to; every
    day if the form cannot be read; version_4_0 to 8 Dec 2026, version_4_0_legacy after): a later
    issue would be refused or served as v5, a request wasted on the shared queue. Once a GloFAS fill uses its whole FILL_WAIT (EWDS
    stalled), no more GloFAS this run. Never raises; returns the days it filled."""
    today = today or datetime.now(UTC).date()
    stop = R._STARTED + JOB_BUDGET
    if until is not None:
        stop = min(stop, until)
    try:
        blob = f"{R.BACKFILL}/season/{today.year}.parquet"
        held = stratus.load_parquet_from_blob(blob, stage="dev") if R.blob_exists(blob) else None
    except Exception as err:  # noqa: BLE001 - without it a day may be filled twice, not wrongly
        print(f"backfill: stored fills not read ({type(err).__name__}); trying every gap")
        held = None
    d = pd.Series(pd.to_datetime(season.loc[season.met.isna(), "issue_date"].unique()))
    d = d[d < pd.Timestamp(today)]
    days = sorted((t.date() for t in d), reverse=True)
    done = []
    skip = set() if only is None else set(R.PARTS) - set(only)
    v4_to = R.v4_archived_to() if days and "glofas" not in skip else None
    if v4_to is not None and days[0] > v4_to:
        print(f"backfill: EWDS lists GloFAS v4.0 to {v4_to}; no GloFAS asked for after it")
    for issue in days:
        if datetime.now(UTC) >= stop:
            print(f"backfill: out of time; {issue} and earlier left for later")
            break
        record = season[season.issue_date == pd.Timestamp(issue)]
        filled = set()
        if held is not None:
            mine = held[held.issue_date == pd.Timestamp(issue)]
            filled = set(map(tuple, complete(mine)[KEY].drop_duplicates().to_numpy()))
        t0 = datetime.now(UTC)
        day_skip = skip | ({"glofas"} if v4_to is not None and issue > v4_to else set())
        try:
            glofas = "glofas" in {R.part_of(*k, inp) for k in todo(record, inp, filled, day_skip)}
            got = fill_gaps(
                issue, inp, record, filled, deadline=min(t0 + FILL_WAIT, stop), skip=day_skip
            )
        except Exception as err:  # noqa: BLE001 - the day stays a gap; the next run tries again
            print(f"backfill {issue}: failed ({type(err).__name__}: {str(err)[:120]})")
            continue
        finally:
            if datetime.now(UTC) - t0 >= FILL_WAIT:  # a stalled EWDS queue: leave it alone
                skip.add("glofas")
        if got is not None:
            done.append(issue)
        if glofas and "glofas" in skip:
            print("backfill: EWDS held a GloFAS request the whole wait; no more GloFAS this run")
    return done


def main(day: str) -> None:
    issue = date.fromisoformat(day)
    if issue.month not in R.SEASON_MONTHS:
        raise SystemExit(f"{issue}: outside the October-December window")
    if issue >= datetime.now(UTC).date():
        raise SystemExit(f"{issue}: not over yet; the daily job evaluates the current day")
    daily = f"{R.OUT}/daily/{issue:%Y-%m-%d}.parquet"
    if R.blob_exists(daily):
        record = stratus.load_parquet_from_blob(daily, stage="dev")
        if not gaps(record):
            raise SystemExit(f"{issue}: the daily job ran that day and evaluated every trigger")
        if fill_gaps(issue, R.Inputs(), record) is None:
            raise SystemExit(f"{issue}: nothing new stored; run it again")
        return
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
