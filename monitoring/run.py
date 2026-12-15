"""Evaluate all four zones for one issue day (used by monitoring/daily.py), or replay past days.

  uv run python monitoring/run.py 2026-11-18            replay one past issue day
  uv run python monitoring/run.py 2026-10-01 2026-11-18 replay a range

A replay reads the same products as the daily job, except: CPC soil moisture is the day before the issue
(live: the latest file, ~2 days behind); Lake Kyoga uses every pass up to the issue day, not only
those NASA had published by then (~1 week behind). So a replay is kept apart from the operational
record: it writes under private/monitoring/replay/, never the files daily.py reads.

The results carry the Elgon partner thresholds, so everything is written under private/ on the
dev blob. GloFAS files are cached under data/glofas/raw/forecast_monitoring/ (gitignored).
"""

from __future__ import annotations

import io
import os
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import numpy as np
import ocha_stratus as stratus
import pandas as pd
import xarray as xr

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from monitoring import evaluate as ev
from monitoring import feeds
from monitoring.static import CONFIG, PRIVATE_STATIC, STATIC, forecast_grid
from pipeline.build_openmeteo_runs_adm2 import daily_frame, district_points, fetch
from src.constants import PROJECT_PREFIX, ZONES
from src.frameworks import read_private_config
from src.zones import load_adm2

GLOFAS_CACHE = ROOT / "data" / "glofas" / "raw" / "forecast_monitoring"
GLOFAS_CACHE_V5 = ROOT / "data" / "glofas" / "raw" / "forecast_monitoring_v5"  # apart: never v4
OUT = f"{PROJECT_PREFIX}/private/monitoring"  # operational record, written by daily.py
V5_OUT = f"{OUT}/glofas_v5"  # GloFAS v5 for the restricted page, one file per day: not the record
REPLAY = f"{OUT}/replay"
BACKFILL = f"{OUT}/backfill"  # calculated later (backfill.py): days the job did not run, and
# the triggers a run could not evaluate on the day
SEASON_MONTHS = (10, 11, 12)
ZONE_ORDER = ("teso_kyoga", "elgon", "karamoja", "adjumani")


class Inputs:
    """Everything fixed for a run: static tables, thresholds, the partner config, boundaries."""

    def __init__(self):
        self.units = stratus.load_parquet_from_blob(f"{STATIC}/teso_units.parquet", stage="dev")
        self.cells = stratus.load_parquet_from_blob(
            f"{PRIVATE_STATIC}/elgon_t2_cells.parquet", stage="dev"
        )
        self.thr = pd.read_csv(
            io.BytesIO(stratus.load_blob_data(f"{CONFIG}/thresholds.csv", stage="dev"))
        )
        self.cfg = read_private_config("partner_triggers.local.json")
        if self.cfg is None:
            raise SystemExit("partner config unavailable: the Elgon trigger cannot be evaluated")
        self.adm = load_adm2()
        self.name_of = dict(zip(self.adm.ADM2_PCODE, self.adm.ADM2_EN, strict=True))
        need = (
            set(ZONES["karamoja"].core)
            | set(ZONES["adjumani"].core + ZONES["adjumani"].tier2)
            | set(self.cfg["districts"])
        )
        self.polys = self.adm[self.adm.ADM2_EN.isin(need)][["ADM2_PCODE", "geometry"]]
        self.elgon_adm = self.adm[self.adm.ADM2_EN.isin(self.cfg["districts"])]
        sh = stratus.load_parquet_from_blob(
            f"{PROJECT_PREFIX}/processed/cpc_soil/cpc_soil_adm2_daily.parquet", stage="dev"
        )
        self.soil_hist = sh[sh.pcode.isin(self.elgon_adm.ADM2_PCODE)]
        self._passes = None
        self._v5 = None

    @property
    def passes(self) -> pd.DataFrame:
        if self._passes is None:
            self._passes = feeds.kyoga_levels()
        return self._passes

    @property
    def v5(self) -> tuple[pd.DataFrame, pd.DataFrame]:
        """(Teso units, Elgon T2 cells) on GloFAS v5 levels (monitoring/static.py v5)."""
        if self._v5 is None:
            self._v5 = (
                stratus.load_parquet_from_blob(f"{STATIC}/teso_units_v5.parquet", stage="dev"),
                stratus.load_parquet_from_blob(
                    f"{PRIVATE_STATIC}/elgon_t2_cells_v5.parquet", stage="dev"
                ),
            )
        return self._v5


# --- GloFAS ------------------------------------------------------------------------------------


_OPENED: dict[Path, object] = {}


def _cached(issue: date):
    """`issue` from the cache, steps from every file that holds it, joined (a backfill can hold
    some steps in one file and the rest in another). Names: glofas_fc<tag>_<first>_<last day>.zip.
    May hold fewer steps than Teso reads; the caller decides what it can evaluate."""
    parts = []
    for f in sorted(GLOFAS_CACHE.glob("glofas_fc*.zip")):
        first, last_day = f.stem.split("_")[-2:]
        first = date.fromisoformat(first)
        if first <= issue <= first.replace(day=int(last_day)):
            if f not in _OPENED:
                _OPENED[f] = feeds.open_glofas(f)
            parts.append(_OPENED[f].sel(issue=pd.Timestamp(issue)))
    if not parts:
        return None
    da = xr.concat(parts, dim="lead_day").sortby("lead_day")
    da = da.isel(lead_day=~pd.Index(da.lead_day.values).duplicated())
    return da


def on_grid(da):
    """Onto the static grid the Teso cell indices refer to (a nudged request can add a column)."""
    lat, lon = forecast_grid()
    return da.sel(lat=lat, lon=lon, method="nearest", tolerance=1e-3)


_STARTED = datetime.now(UTC)
PAST_ISSUE_WAIT = timedelta(hours=3)


def glofas_deadline(issue: date) -> datetime:
    """When the daily job stops waiting for EWDS (GLOFAS_DEADLINE_UTC, HH:MM on the issue day,
    default 17:30): the email then goes out with the GloFAS triggers marked not evaluated, rather
    than the job timing out with no email at all. For a past issue (a manual re-run) the
    issue-day deadline has already gone, so the wait is PAST_ISSUE_WAIT from the job's start."""
    if issue < _STARTED.date():
        return _STARTED + PAST_ISSUE_WAIT
    h, m = map(int, os.getenv("GLOFAS_DEADLINE_UTC", "17:30").split(":"))
    return datetime(issue.year, issue.month, issue.day, h, m, tzinfo=UTC)


_VERSIONS: dict[str, str] | None = None  # set once a check succeeds; a failure is retried


def _label(version: str) -> str:
    """version_4_0 -> v4.0"""
    return "v" + version.removeprefix("version_").replace("_", ".")


def glofas_versions() -> dict[str, str] | None:
    """The versions the EWDS form offers for the GloFAS forecast (feeds.glofas_versions), or
    None if the check failed (catalogue down, or a form with no versions listed). A success is
    kept for the process; a failure is retried on the next call."""
    global _VERSIONS
    if _VERSIONS is None:
        try:
            versions = feeds.glofas_versions()
            if not versions:
                raise ValueError("no system versions on the form")
            print(f"EWDS GloFAS versions: {versions}")
            _VERSIONS = versions
        except Exception as err:  # noqa: BLE001 - reported, retried; not a version change
            print(f"WARNING: GloFAS version check failed ({type(err).__name__}: {err})")
    return _VERSIONS


def glofas_v4_gone(issue: date | None = None) -> bool:
    """True once the EWDS form, read successfully, no longer offers v4.0 (the version every
    GloFAS threshold here was fitted on) under its name for `issue` (feeds.v4_version; today
    by default). A failed check is not a change: the request names the version."""
    versions = glofas_versions()
    name = feeds.v4_version(issue or datetime.now(UTC).date())
    return versions is not None and name not in versions


def glofas_version_status(issue: date | None = None) -> str:
    """One line for the email: what the version check found, and, on a day the issue was not
    available as v4.0 (`issue` in _NOT_V4), that, so the line matches the GloFAS rows."""
    v4 = _label(feeds.GLOFAS_VERSION)
    versions = glofas_versions()
    if versions is None:
        return f"GloFAS forecasts requested as {v4}; the EWDS version list was NOT checked today"
    if glofas_v4_gone(issue):
        return f"EWDS no longer serves GloFAS {v4}, the version of the GloFAS thresholds"
    if issue in _NOT_V4:
        to = v4_archived_to()
        listed = f"lists {v4} forecasts to {to:%d %b}" if to else f"still lists {v4}"
        return (
            f"GloFAS forecasts requested as {v4}: the EWDS form {listed}, and the "
            f"{issue:%d %b} issue was not available as {v4}, the only version the triggers "
            "read (checked today)"
        )

    def num(v: str) -> tuple[int, ...]:  # version_10_0 after version_4_0
        return tuple(int(x) for x in v.removeprefix("version_").split("_") if x.isdigit())

    newer = sorted((v for v in versions if num(v) > num(feeds.GLOFAS_VERSION)), key=num)
    also = f" alongside {', '.join(map(_label, newer))}" if newer else ""
    return f"GloFAS forecasts: {v4}, still served by EWDS{also} (checked today)"


_NUDGE: dict[date, int] = {}  # per issue, kept across daily.py waits: never re-ask an area


class NotV4(RuntimeError):
    """What EWDS delivered for the v4.0 request is not shown to be v4.0 (run.check_v4)."""


_NOT_V4: dict[date, str] = {}  # issues not available as v4.0 and not waited for, this process
# v4.0 counts as being archived day by day when the form lists it to within this many days of
# the issue (the form lags what EWDS serves); then a v5 delivery means "not yet", asked again
V4_ARCHIVE_LAG = timedelta(days=2)


def v4_archived_to() -> date | None:
    """The last issue the EWDS form lists for v4.0 under either of its names
    (feeds.glofas_last_issue: version_4_0 to 8 Dec 2026, version_4_0_legacy after); None if the
    catalogue could not be read."""
    try:
        return feeds.glofas_last_issue((feeds.GLOFAS_VERSION, feeds.GLOFAS_V4_LEGACY))
    except Exception as err:  # noqa: BLE001 - treated as v4.0 behind: today is not waited for
        print(f"WARNING: v4.0 archive dates not read ({type(err).__name__}: {str(err)[:120]})")
        return None


def check_v4(issue: date, path: Path) -> None:
    """Raise NotV4 unless the zip EWDS delivered for the v4.0 request holds v4.0. Asked as
    version_4_0 for an issue after 8 Dec 2026, EWDS served the v5.0 forecast (11 Dec 2026),
    but the files say which: data_version-4.0_*.nc, data_version-4.0-expver4_*.nc
    (version_4_0_legacy) or data_version-5.0_*.nc. No version in the names is not shown to be
    v4.0.

    An issue served as another version: if the form lists v4.0 to within V4_ARCHIVE_LAG of the
    issue, v4.0 is being archived day by day and this issue may arrive later today, so it is
    asked for again (daily.py keeps waiting, each time with a new area, so EWDS cannot serve
    the v5 product back). Otherwise v4.0 is behind and the issue is remembered for the process:
    not asked for again today, and the email does not wait. A request EWDS refuses (an issue
    not archived yet) is not this case: glofas_issue asks again on the next try."""
    found = feeds.glofas_file_versions(path)
    if found == {"4.0"}:
        return
    if found:
        served = f"EWDS served GloFAS v{', v'.join(sorted(found))} for the v4.0 request"
        to = v4_archived_to()
        if to is not None and to >= issue - V4_ARCHIVE_LAG:
            raise NotV4(
                f"GloFAS {issue:%d %b}: {served} (v4.0 for this issue not on EWDS yet; "
                f"listed to {to:%d %b}); the GloFAS thresholds are v4"
            )
        _NOT_V4[issue] = (
            f"GloFAS {issue:%d %b}: {served} (v4.0 for this issue not on EWDS yet); "
            "the GloFAS thresholds are v4"
        )
        raise NotV4(_NOT_V4[issue])
    raise NotV4(f"GloFAS {issue:%d %b}: the files EWDS delivered do not say v4.0")


def glofas_issue(issue: date, attempts: int = 1, deadline: datetime | None = None):
    """The forecast for one issue: from a cached file if there is one, else from EWDS. A partial
    issue (fewer than 51 members) is deleted and requested again with a newly nudged area; the
    nudge keeps counting across calls, since EWDS serves a cached partial product back to any
    area it has already seen. One request per call by default: daily.py calls again every
    RETRY_MINUTES, and the account's EWDS queue is shared with other live monitors. `deadline`
    replaces glofas_deadline(issue) (backfill.py gives each filled day its own)."""
    da = _cached(issue)
    offline = os.getenv("GLOFAS_OFFLINE", "").lower() == "true"  # replay from the cache only
    if da is not None and (offline or int(da.lead_day.max()) >= ev.TESO_STEPS):
        return on_grid(da)
    if offline:
        return None
    deadline = deadline or glofas_deadline(issue)
    if datetime.now(UTC) >= deadline:
        raise TimeoutError(f"past the GloFAS deadline ({deadline:%d %b %H:%M} UTC)")
    if glofas_v4_gone(issue):  # replays too
        raise RuntimeError(f"EWDS no longer serves GloFAS {feeds.v4_version(issue)}")
    if issue in _NOT_V4:
        raise NotV4(_NOT_V4[issue])
    path = GLOFAS_CACHE / f"glofas_fc_{issue:%Y-%m-%d}_{issue:%d}.zip"
    # downloaded under a name _cached does not read; kept as `path` only once shown to be v4.0
    pending = path.with_name(f"pending_{path.name}")
    q = None
    for _ in range(attempts):
        k = _NUDGE.get(issue, 0)
        _NUDGE[issue] = k + 1
        try:
            feeds.download_glofas(issue, pending, nudge=k, deadline=deadline)
        except TimeoutError:
            raise  # reported as "GloFAS failed (TimeoutError)": no point asking again today
        except Exception as err:  # noqa: BLE001 - not published yet, or EWDS down: reported
            # asked for again on the next try: daily.py waits for it to WAIT_UNTIL_UTC, even
            # while version_4_0_legacy is archived days behind (the user's call, 15 Dec 2026)
            print(f"GloFAS {issue}: not available ({type(err).__name__}: {str(err)[:120]})")
            return None
        try:
            check_v4(issue, pending)
            q = on_grid(feeds.open_glofas(pending).sel(issue=pd.Timestamp(issue)))
            n = ev.members_present(q)
            if n >= ev.N_MEMBERS:
                pending.replace(path)
                return q
        finally:
            pending.unlink(missing_ok=True)  # not v4.0, partial, or unreadable: never kept
        print(f"GloFAS {issue}: {n} of {ev.N_MEMBERS} members, asking again")
    return q


# --- GloFAS v5, for information ----------------------------------------------------------------

V5_TESO = "IFRC/URCS EAP (GloFAS v5)"


def v5_deadline(issue: date) -> datetime:
    """When the daily job stops waiting for the v5 issue: GLOFAS_V5_WAIT_MINUTES (default 20) from
    now (asked after the email), and never past the v4 GloFAS deadline (glofas_deadline), so the
    run ends well before the task's 8-hour timeout. Read here, not at import: a bad value fails
    the v5 readings only."""
    wait = timedelta(minutes=float(os.getenv("GLOFAS_V5_WAIT_MINUTES") or 20))
    return min(datetime.now(UTC) + wait, glofas_deadline(issue))


_NUDGE_V5: dict[date, int] = {}


def v5_path(issue: date) -> Path:
    return GLOFAS_CACHE_V5 / f"glofas5_fc_{issue:%Y-%m-%d}.zip"


def glofas_v5_issue(issue: date, deadline: datetime):
    """The GloFAS v5 forecast for one issue: from the v5 cache, else one EWDS request polled
    until `deadline` (TimeoutError after it). None if EWDS refuses the request. A partial issue is
    returned (the caller reports it) but not kept, so a later run asks again."""
    path = v5_path(issue)
    if not path.exists():
        if os.getenv("GLOFAS_OFFLINE", "").lower() == "true":  # from the cache only, as v4
            return None
        if datetime.now(UTC) >= deadline:
            raise TimeoutError(f"past the GloFAS v5 wait ({deadline:%H:%M} UTC)")
        k = _NUDGE_V5.get(issue, 0)  # as v4: a re-asked partial issue needs a new area
        _NUDGE_V5[issue] = k + 1
        try:
            feeds.download_glofas(issue, path, nudge=k, deadline=deadline, version=feeds.GLOFAS_V5)
        except TimeoutError:
            raise
        except Exception as err:  # noqa: BLE001 - not published yet, or EWDS down: reported
            print(f"GloFAS v5 {issue}: not available ({type(err).__name__}: {str(err)[:120]})")
            return None
        if (found := feeds.glofas_file_versions(path)) != {"5.0"}:  # as v4: the names say which
            path.unlink()
            print(f"GloFAS v5 {issue}: the delivered files say {sorted(found) or 'no version'}")
            return None
    q = on_grid(feeds.open_glofas(path).sel(issue=pd.Timestamp(issue)))
    if ev.members_present(q) < ev.N_MEMBERS:
        path.unlink()
    return q


def evaluate_v5(issue: date, inp, deadline: datetime | None = None) -> pd.DataFrame:
    """Teso and Elgon T2 on the GloFAS v5 forecast and v5 levels, for the restricted page
    only: never in the record, the season or the email. Teso: ECMWF's v5 5-year
    return-level map, read as the trigger reads the v4 one; Elgon T2: the partner return period
    refitted on the v5 reanalysis. The thresholds are read first: without them, no request."""
    ts = pd.Timestamp(issue)
    t2 = f"{inp.cfg['t2'].get('short', 'partner T2')} on GloFAS v5"
    thr, why = _try("GloFAS v5 levels", lambda: inp.v5)
    q = None
    if thr is not None:
        deadline = deadline or v5_deadline(issue)
        q, err = _try("GloFAS v5", lambda: glofas_v5_issue(issue, deadline))
        why = err or "GloFAS v5 issue not available"
    if q is not None and (n := ev.members_present(q)) < ev.N_MEMBERS:
        q, why = None, f"GloFAS v5 issue incomplete ({n} of {ev.N_MEMBERS} members)"
    steps = int(q.lead_day.max()) if q is not None else 0
    short = f"GloFAS v5 forecast has steps to {24 * steps} h only"
    v5 = "GloFAS v5 forecast"
    if steps >= ev.TESO_STEPS:
        teso = ev.teso(q, thr[0], ts).assign(trigger=V5_TESO, source=v5)
    else:
        teso = missing("teso_kyoga", V5_TESO, v5, issue, why if q is None else short)
    if steps >= ev.T2_STEPS:
        e = ev.elgon_t2(q, thr[1], inp.cfg, ts)
        elgon = e.assign(trigger=t2, source=e.source.str.replace("GloFAS operational forecast", v5))
    else:
        elgon = missing("elgon", t2, v5, issue, why if q is None else short)
    out = pd.concat([teso, elgon], ignore_index=True)
    out.insert(0, "issue_date", ts)
    return out


def write_v5(v5: pd.DataFrame) -> None:
    issue = v5.issue_date.iloc[0]
    d = v5.copy()
    d["met"] = d.met.astype("object")
    stratus.upload_parquet_to_blob(d, f"{V5_OUT}/{issue:%Y-%m-%d}.parquet", stage="dev")


# --- GFS / ICON 72-hour rain -------------------------------------------------------------------


def openmeteo_archive(start: date, end: date, adm) -> pd.DataFrame:
    """72-hour forecasts for issue days start..end from the Open-Meteo archive of past runs:
    the forecast issued on D is lead 0 at D + lead 1 at D+1 + lead 2 at D+2 (as in
    pipeline/build_openmeteo_runs_adm2.py). Returns (issue_date, pcode, district, model, mm_72h)."""
    parts = []
    for _, r in adm.iterrows():
        pts = district_points(r.geometry)
        resp = fetch(pts, start.isoformat(), (end + timedelta(days=2)).isoformat())
        d = (
            pd.concat([daily_frame(x) for x in resp])
            .groupby(["date", "model", "lead_day"], as_index=False)
            .precip_mm.mean()
        )
        d["issue_date"] = d.date - pd.to_timedelta(d.lead_day, unit="D")
        s = d.groupby(["issue_date", "model"]).precip_mm.agg(["sum", "count"]).reset_index()
        s = s[s["count"] == 3]  # all three days present
        parts.append(
            s.rename(columns={"sum": "mm_72h"}).assign(pcode=r.ADM2_PCODE, district=r.ADM2_EN)
        )
    out = pd.concat(parts, ignore_index=True)
    lo, hi = pd.Timestamp(start), pd.Timestamp(end)
    return out[(out.issue_date >= lo) & (out.issue_date <= hi)].drop(columns="count")


# --- one issue ---------------------------------------------------------------------------------


def missing(zone: str, trigger: str, source: str, issue: date, why: str) -> pd.DataFrame:
    return ev.frame(
        [
            dict(
                zone=zone,
                trigger=trigger,
                place="",
                value=np.nan,
                threshold=np.nan,
                unit="",
                met=None,
                detail=why,
                source=source,
                source_date="",
            )
        ]
    )


def _try(what: str, fn):
    """Run one source; an outage of one product must not stop the other zones."""
    try:
        return fn(), None
    except Exception as err:  # noqa: BLE001 - reported as a gap in the output and the email
        print(f"{what}: failed ({type(err).__name__}: {str(err)[:160]})")
        if isinstance(err, NotV4):
            return None, str(err)
        why = str(err) if isinstance(err, TimeoutError) else type(err).__name__
        return None, f"{what} failed ({why[:120]})"


PARTS = ("glofas", "t3", "chirps", "lake")  # what evaluate_issue reads, source by source


def part_of(zone: str, trigger: str, inp: Inputs) -> str:
    """The part of evaluate_issue (PARTS) that makes a trigger's rows."""
    if zone == "teso_kyoga":
        return "glofas"
    if zone == "elgon":
        return "glofas" if trigger == inp.cfg["t2"].get("short", "partner T2") else "t3"
    if zone == "adjumani" and trigger == "Lake Kyoga 180-day rise":
        return "lake"
    return "chirps"


def evaluate_issue(
    issue: date,
    inp: Inputs,
    live: bool,
    rain72: pd.DataFrame | None = None,
    gl_deadline: datetime | None = None,
    need: set[str] | None = None,
) -> pd.DataFrame:
    """All four zones for one issue day; with `need` (a subset of PARTS), only those parts, so a
    backfill of one missing trigger fetches only its own source."""
    need = set(PARTS) if need is None else set(need)
    ts = pd.Timestamp(issue)
    parts = []
    if "glofas" in need:
        parts += _glofas_part(issue, inp, live, ts, gl_deadline)
    if "t3" in need:
        parts += _t3_part(issue, inp, live, ts, rain72)
    if "chirps" in need:
        parts += _chirps_part(issue, inp, ts)
    if "lake" in need:
        parts += _lake_part(issue, inp, ts)
    out = pd.concat([p for p in parts if len(p)], ignore_index=True)
    out.insert(0, "issue_date", ts)
    return out


def _glofas_part(issue, inp, live, ts, gl_deadline) -> list[pd.DataFrame]:
    parts = []
    t2_label = inp.cfg["t2"].get("short", "partner T2")
    gl_source = "GloFAS"
    if live and glofas_v4_gone(issue):  # nothing to request: the thresholds are v4
        q, gl_source = None, "GloFAS version"
        gl_why = (
            f"EWDS no longer serves GloFAS {_label(feeds.GLOFAS_VERSION)}; the GloFAS "
            "thresholds are v4 and must be refitted"
        )
    else:
        q, err = _try(
            "GloFAS",
            lambda: (
                glofas_issue(issue, deadline=gl_deadline) if gl_deadline else glofas_issue(issue)
            ),
        )
        gl_why = err or "GloFAS issue not available"
        if issue in _NOT_V4:  # nothing to wait for today: daily.py does not hold the email
            gl_source = "GloFAS version"
    if q is not None and (n := ev.members_present(q)) < ev.N_MEMBERS:
        q, gl_why = None, f"GloFAS issue incomplete ({n} of {ev.N_MEMBERS} members)"
    steps = int(q.lead_day.max()) if q is not None else 0
    short = f"GloFAS forecast has steps to {24 * steps} h only"
    if steps >= ev.TESO_STEPS:
        parts.append(ev.teso(q, inp.units, ts))
    else:
        why = gl_why if q is None else short
        parts.append(missing("teso_kyoga", "IFRC/URCS EAP (GloFAS)", gl_source, issue, why))
    if steps >= ev.T2_STEPS:
        parts.append(ev.elgon_t2(q, inp.cells, inp.cfg, ts))
    else:
        why = gl_why if q is None else short
        parts.append(missing("elgon", t2_label, gl_source, issue, why))
    return parts


def _t3_part(issue, inp, live, ts, rain72) -> list[pd.DataFrame]:
    """T3 rain: the GEFS control run, the series the backtest was calibrated on."""
    t3_label = inp.cfg.get("t3", {}).get("short", "partner T3")
    err = None
    if rain72 is None:
        rain72, err = _try("GEFS control", lambda: feeds.gefs_c00_72h(issue, inp.elgon_adm))
    soil, soil_err = _try(
        "CPC soil moisture",
        lambda: (
            feeds.cpc_soil_latest(issue, inp.polys)
            if live
            else feeds.cpc_soil(issue - timedelta(days=1), inp.polys)
        ),
    )
    soil = soil[soil.pcode.isin(inp.elgon_adm.ADM2_PCODE)] if soil is not None else None
    why = err or "the 00 UTC GEFS control run is not published yet"
    if rain72 is not None and not rain72.empty:
        if soil is None:
            print(f"CPC soil moisture: {soil_err or 'no file in the last 7 days'}")
        return [ev.elgon_t3(rain72, soil, inp.soil_hist, inp.cfg, ts)]
    return [missing("elgon", t3_label, "GEFS control", issue, why)]


def _chirps_part(issue, inp, ts) -> list[pd.DataFrame]:
    parts = []
    cg, err = _try("CHIRPS3-GEFS", lambda: feeds.chirps3_gefs(issue, inp.polys))
    for z in ("karamoja", "adjumani"):
        if cg is not None:
            parts.append(ev.rain_zone(z, cg, inp.thr, inp.name_of, ts))
        else:
            why = err or "issue not published"
            parts.append(missing(z, "CHIRPS3-GEFS 5-day rain", "CHIRPS3-GEFS", issue, why))
    return parts


def _lake_part(issue, inp, ts) -> list[pd.DataFrame]:
    lake, err = _try("Lake Kyoga (NASA GWM)", lambda: ev.adjumani_lake(inp.passes, inp.thr, ts))
    if lake is not None:
        return [lake]
    return [missing("adjumani", "Lake Kyoga 180-day rise", "NASA GWM", issue, err)]


def zone_summary(day: pd.DataFrame) -> pd.DataFrame:
    """Per zone for one issue: met / not met / incomplete, and which triggers were met where."""
    rows = []
    for z in ZONE_ORDER:
        g = day[day.zone == z]
        met = g[g.met.eq(True)]
        gaps = g[g.met.isna()]
        status = "met" if len(met) else ("incomplete" if len(gaps) else "not met")
        rows.append(
            dict(
                issue_date=day.issue_date.iloc[0],
                zone=z,
                status=status,
                met_by="; ".join(sorted({f"{r.trigger}: {r.place}" for r in met.itertuples()})),
                gaps="; ".join(sorted(set(gaps.detail))),
            )
        )
    return pd.DataFrame(rows)


def write(day: pd.DataFrame, prefix: str = OUT) -> None:
    issue = day.issue_date.iloc[0]
    d = day.copy()
    d["met"] = d.met.astype("object")
    stratus.upload_parquet_to_blob(d, f"{prefix}/daily/{issue:%Y-%m-%d}.parquet", stage="dev")


def main(start: str, end: str | None = None) -> None:
    """Replay past issue days; results go under REPLAY, apart from the operational record."""
    d0 = date.fromisoformat(start)
    d1 = date.fromisoformat(end) if end else d0
    inp = Inputs()
    days, summaries = [], []
    for k in range((d1 - d0).days + 1):
        issue = d0 + timedelta(days=k)
        if issue.month not in SEASON_MONTHS:
            continue
        day = evaluate_issue(issue, inp, live=False)  # GEFS runs stay on NOAA's archive
        write(day, REPLAY)
        s = zone_summary(day)
        print(f"{issue}: " + ", ".join(f"{r.zone} {r.status}" for r in s.itertuples()))
        days.append(day)
        summaries.append(s)
    if not days:
        print("no issue day in the October-December window")
        return
    for new, name in (
        (pd.concat(days, ignore_index=True), f"{d0.year}.parquet"),
        (pd.concat(summaries, ignore_index=True), f"{d0.year}_zones.parquet"),
    ):
        append(new, f"{REPLAY}/season/{name}")


def backfilled(season: pd.DataFrame, days: int | None = None) -> pd.DataFrame | None:
    """Readings calculated later (monitoring/backfill.py) that the operational record does not
    hold: whole days the job did not run, and the triggers a run could not evaluate on the day
    (only where the record has that trigger not evaluated). Up to the record's last day and,
    with `days`, within that many days of it (today included). The email's chart and
    season table count all of them with the record."""
    last = pd.Timestamp(season.issue_date.max())
    blob = f"{BACKFILL}/season/{last.year}.parquet"
    if not blob_exists(blob):
        return None
    b = stratus.load_parquet_from_blob(blob, stage="dev")
    key = ["issue_date", "zone", "trigger"]
    gaps = pd.MultiIndex.from_frame(season.loc[season.met.isna(), key].drop_duplicates())
    keep = ~b.issue_date.isin(season.issue_date.unique()) | b.set_index(key).index.isin(gaps)
    keep &= b.issue_date <= last
    if days is not None:
        keep &= b.issue_date > last - pd.Timedelta(days=days)
    return b[keep]


def blob_exists(blob: str) -> bool:
    return stratus.get_container_client(stage="dev").get_blob_client(blob).exists()


def append(new: pd.DataFrame, blob: str) -> None:
    """Replace the issue days in `new` within the season file, keep the rest."""
    if blob_exists(blob):
        old = stratus.load_parquet_from_blob(blob, stage="dev")
        new = pd.concat([old[~old.issue_date.isin(new.issue_date.unique())], new])
    if "met" in new:
        new["met"] = new.met.astype("object")
    out = new.sort_values("issue_date").reset_index(drop=True)
    stratus.upload_parquet_to_blob(out, blob, stage="dev")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit("usage: run.py START [END]  (the daily job is monitoring/daily.py)")
    main(*sys.argv[1:3])
