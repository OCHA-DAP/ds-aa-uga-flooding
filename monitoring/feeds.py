"""Live data feeds for the Uganda flood trigger monitor.

One reader per operational source, each returning a small table for one issue day:

  chirps3_gefs   CHIRPS3-GEFS 5-day rainfall forecast (CHC), per district mean and max.
                 Same file and zonal statistics as pipeline/build_chirps3_gefs_adm2.py, which
                 built the v3 calibration record. Published the same day, usually by mid-morning UTC.
  cpc_soil       NOAA CPC daily soil moisture (Leaky Bucket, 0.5 deg), per district mean, from the
                 daily GeoTIFF folder (about 2 days behind). Same reduction as
                 pipeline/build_cpc_soil_adm2.py.
  kyoga_levels   NASA Global Water Monitor 10-day altimetry for Lake Kyoga (lake000398), streamed
                 out of the bulk archive (the lake's file is near the start, so ~1 s). About a
                 week behind.
  gefs_c00_72h   72-hour rainfall from the 00 UTC GEFS control run (NOAA, 0.25 deg), district
                 mean: the series the Mount Elgon rain backtest used (the GEFS v12 reforecast
                 control, pipeline/build_gefs_reforecast_adm2.py), read the same way. Published
                 about 04:30 UTC.
  openmeteo_72h  GFS and ICON 72-hour rainfall from the Open-Meteo forecast API, averaged over
                 points inside each district, as in pipeline/build_openmeteo_runs_adm2.py.
                 Not used by the triggers since 25 Nov 2026 (kept for the replay page).
  glofas         GloFAS forecast (EWDS cems-glofas-forecast), control + 50 perturbed members,
                 daily steps, asked for as GLOFAS_VERSION (v4.0) by name: every GloFAS threshold
                 here was fitted on v4. Since EWDS's form of 10 Dec 2026, v5.0 is the operational
                 version and v4.0 a legacy one; glofas_versions() reads which versions the form
                 still offers, so the day v4.0 goes the email says so. Since the form of
                 14 Dec 2026 v4.0 has two names by issue date: version_4_0 to 8 Dec 2026 and
                 version_4_0_legacy from 9 Dec (v4_version picks one). version_4_0 asked for
                 a later issue serves the v5.0 forecast (11 Dec 2026); the files' names say
                 which version they hold (run.check_v4).
                 The v5.0 forecast (GLOFAS_V5) is requested separately, for the restricted
                 page only: never read by a trigger.
"""

from __future__ import annotations

import json
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import rasterio
import xarray as xr
from rasterio.io import MemoryFile
from rasterio.windows import bounds as window_bounds
from rasterio.windows import from_bounds

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pipeline.build_openmeteo_runs_adm2 import district_points
from src.constants import UGA_BOX
from src.datasources.chirps_gefs import read_windowed_url, url_5day_v3
from src.datasources.lake_levels import parse_gwm
from src.zonal import zonal_stats

CPC_DAILY = "https://ftp.cpc.ncep.noaa.gov/wd51yf/global_daily/GeoTIFF/w.{day:%Y%m%d}.tif"
GWM_ARCHIVE = "https://earth.gsfc.nasa.gov/gwm/zip/lake.10.tar.gz"
KYOGA_ID = "lake000398"
OPENMETEO = "https://api.open-meteo.com/v1/forecast"
OPENMETEO_MODELS = ("gfs_seamless", "icon_global")


def _retry(fn, attempts: int = 4, wait: float = 5.0):
    for i in range(attempts):
        try:
            return fn()
        except Exception:
            if i == attempts - 1:
                raise
            time.sleep(wait * 2**i)
    raise RuntimeError("unreachable")


# --- CHIRPS3-GEFS ------------------------------------------------------------------------------


def _http_status(url: str) -> int:
    req = urllib.request.Request(url, method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status
    except urllib.error.HTTPError as err:
        return err.code


def chirps3_gefs(issue: date, polys) -> pd.DataFrame | None:
    """5-day forecast accumulation from `issue`, per district (pcode, mean, max).
    None only when CHC answers 404 (not published yet). CHC also rate-limits (429): any other
    failure is retried with backoff and then raised, so it is reported as a failure, never as
    "not published"."""
    url = url_5day_v3(issue)
    if _http_status(url) == 404:  # one request while the file is not out yet
        return None
    try:
        arr, bounds, wkt = _retry(lambda: read_windowed_url(url), attempts=4, wait=10.0)
    except rasterio.errors.RasterioIOError:
        if _http_status(url) == 404:
            return None
        raise
    df = zonal_stats(arr, bounds, wkt, polys)
    df.insert(0, "issue_date", pd.Timestamp(issue))
    return df


# --- CPC soil moisture -------------------------------------------------------------------------


def _read_cpc(data: bytes):
    with MemoryFile(data) as mf, mf.open() as ds:
        w = from_bounds(*UGA_BOX, ds.transform).round_offsets(op="floor").round_lengths(op="ceil")
        arr = ds.read(1, window=w).astype("float32")
        if ds.nodata is not None:
            arr[arr == ds.nodata] = np.nan
        arr[arr < 0] = np.nan
        crs = ds.crs.to_wkt() if ds.crs else rasterio.crs.CRS.from_epsg(4326).to_wkt()
        return arr, window_bounds(w, ds.transform), crs


def cpc_soil(day: date, polys) -> pd.DataFrame | None:
    """CPC soil moisture (mm) for one day, per district (pcode, mean, max). None if not out yet."""
    url = CPC_DAILY.format(day=day)
    try:
        data = _retry(lambda: urllib.request.urlopen(url, timeout=120).read(), attempts=2)
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return None
        raise
    df = zonal_stats(*_read_cpc(data), polys)
    df.insert(0, "date", pd.Timestamp(day))
    return df


def cpc_soil_latest(before: date, polys, max_back: int = 7) -> pd.DataFrame | None:
    """The most recent CPC day strictly before `before` (the backtest reads the day before issue;
    the live file is ~2 days behind, so the day actually used is reported with the value)."""
    for k in range(1, max_back + 1):
        df = cpc_soil(before - timedelta(days=k), polys)
        if df is not None:
            return df
    return None


# --- Lake Kyoga --------------------------------------------------------------------------------


def kyoga_levels() -> pd.DataFrame:
    """All Lake Kyoga passes (date, height_m, ...) from the current NASA GWM 10-day archive."""

    def get() -> str:
        with (
            urllib.request.urlopen(GWM_ARCHIVE, timeout=600) as r,
            tarfile.open(fileobj=r, mode="r|gz") as tar,
        ):
            for m in tar:
                if KYOGA_ID in m.name and m.name.endswith(".txt"):
                    return tar.extractfile(m).read().decode("latin-1")
        raise FileNotFoundError(f"{KYOGA_ID} not in {GWM_ARCHIVE}")

    return parse_gwm(_retry(get), "kyoga")


# --- Open-Meteo GFS / ICON ---------------------------------------------------------------------


def openmeteo_72h(issue: date, adm) -> pd.DataFrame:
    """72-hour rainfall forecast from 00 UTC on `issue` (valid days issue .. issue+2), per district
    and model: the mean over points inside the district of each point's 72-hour total.
    Returns (pcode, district, model, mm_72h, n_points, hours)."""
    rows = []
    for _, r in adm.iterrows():
        pts = district_points(r.geometry)
        q = dict(
            latitude=",".join(str(p[0]) for p in pts),
            longitude=",".join(str(p[1]) for p in pts),
            hourly="precipitation",
            models=",".join(OPENMETEO_MODELS),
            start_date=issue.isoformat(),
            end_date=(issue + timedelta(days=2)).isoformat(),
            timezone="UTC",
        )
        url = f"{OPENMETEO}?{urllib.parse.urlencode(q)}"
        out = _retry(lambda url=url: json.load(urllib.request.urlopen(url, timeout=120)))
        out = out if isinstance(out, list) else [out]
        for m in OPENMETEO_MODELS:
            col = f"precipitation_{m}"
            tot = [pd.Series(p["hourly"][col], dtype="float64") for p in out]
            hours = min(int(s.notna().sum()) for s in tot)
            # a total over fewer than 72 hours would read low and could hide a trigger
            mm = float(np.mean([s.sum() for s in tot])) if hours == 72 else np.nan
            rows.append(
                dict(
                    pcode=r.ADM2_PCODE,
                    district=r.ADM2_EN,
                    model=m,
                    mm_72h=mm,
                    n_points=len(pts),
                    hours=hours,
                )
            )
        time.sleep(1)
    return pd.DataFrame(rows)


# --- GEFS control run -------------------------------------------------------------------------

GEFS_C00 = (
    "https://noaa-gefs-pds.s3.amazonaws.com/gefs.{day:%Y%m%d}/00/atmos/pgrb2sp25/"
    "gec00.t00z.pgrb2s.0p25.f{hour:03d}"
)


def _apcp_range(idx: str, hour: int) -> tuple[int, int | None]:
    """Byte range of the 6-hour APCP accumulation ending at `hour` in one GEFS file's index."""
    lines = [ln.split(":") for ln in idx.strip().splitlines()]
    for i, ln in enumerate(lines):
        if ln[3] == "APCP" and ln[5].startswith(f"{hour - 6}-{hour} hour acc"):
            end = int(lines[i + 1][1]) - 1 if i + 1 < len(lines) else None
            return int(ln[1]), end
    raise ValueError(f"no {hour - 6}-{hour} h APCP message in the index")


def gefs_c00_72h(issue: date, adm) -> pd.DataFrame | None:
    """72-hour rainfall from the 00 UTC GEFS control run of `issue`, per district: the 6-hour
    accumulations ending at 6, 12, ..., 72 h summed, then the area-weighted district mean, as
    pipeline/build_gefs_reforecast_adm2.py built the backtest series from the v12 reforecast.
    Returns (pcode, district, model, mm_72h); None when the run is not published (404)."""
    total = bounds = wkt = None
    for hour in range(6, 73, 6):
        u = GEFS_C00.format(day=issue, hour=hour)
        try:
            idx = _retry(lambda u=u: urllib.request.urlopen(u + ".idx", timeout=60).read())
        except urllib.error.HTTPError as err:
            if err.code == 404:
                return None
            raise
        a, b = _apcp_range(idx.decode(), hour)
        rng = f"bytes={a}-{'' if b is None else b}"
        req = urllib.request.Request(u, headers={"Range": rng})
        data = _retry(lambda req=req: urllib.request.urlopen(req, timeout=120).read())
        with tempfile.NamedTemporaryFile(suffix=".grib2", delete=False) as f:
            f.write(data)
            path = f.name
        try:
            with rasterio.open(path) as ds:
                w = (
                    from_bounds(*UGA_BOX, ds.transform)
                    .round_offsets(op="floor")
                    .round_lengths(op="ceil")
                )
                arr = ds.read(1, window=w).astype("float32")
                if total is None:
                    total, bounds, wkt = arr, window_bounds(w, ds.transform), ds.crs.to_wkt()
                else:
                    total = total + arr
        finally:
            Path(path).unlink(missing_ok=True)
    df = zonal_stats(total, bounds, wkt, adm[["ADM2_PCODE", "geometry"]])
    df["district"] = df.pcode.map(dict(zip(adm.ADM2_PCODE, adm.ADM2_EN, strict=True)))
    return df.rename(columns={"mean": "mm_72h"}).assign(model="gefs_c00")[
        ["pcode", "district", "model", "mm_72h"]
    ]


# --- GloFAS forecast ---------------------------------------------------------------------------


def glofas_versions() -> dict[str, str]:
    """The system versions the EWDS request form offers for the GloFAS forecast, each with its
    label: its group's on the form of 10 Dec 2026 ({"version_5_0": "Operational",
    "version_4_0": "Legacy versions"}), else its own on the form of 14 Dec 2026, which has no
    groups ({"version_5_0": "Version 5.0", "version_4_0": "Version 4.0",
    "version_4_0_legacy": "Version 4.0 legacy"}). Empty if the form has no system_version
    field."""
    from src.datasources.glofas import _client

    form = (
        _client(wait_until_complete=False, retry_max=3, sleep_max=10)
        .client.get_collection("cems-glofas-forecast")
        .form
    )
    for w in form:
        if w.get("name") == "system_version":
            details = w.get("details", {})
            if groups := details.get("groups"):
                return {v: g.get("label", "") for g in groups for v in g.get("values", [])}
            labels = details.get("labels", {})
            return {v: labels.get(v, "") for v in details.get("values", [])}
    return {}


# N, W, S, E: Teso (every admin area at levels 2-4 of the six districts, all_touched) and the
# Elgon zone, with a margin. monitoring/static.py checks that every cell it uses is inside.
GLOFAS_AREA = [2.75, 32.85, 0.45, 35.1]
# A step's valid_time is the END of its 24-hour mean (the reanalysis is labelled the same way).
# The 24 h step is the issue day itself, the IBF portal's lead day 0, so its lead days 0-5 are
# the steps to 144 h. The Elgon exposure backtest dated an exceedance 5 days early: the 120 h step.
GLOFAS_LEAD_HOURS = list(range(24, 145, 24))  # Teso reads to 144 h, Elgon to 120 h


# The version every GloFAS threshold here was fitted on. Named in the request: on the EWDS form
# of 10 Dec 2026 "operational" is gone and version_5_0 is the operational version. The old
# request ("operational", hydrological_model, the old variable name) fails with
# MultiAdaptorNoDataError on that form, even for issues v4.0 has (checked 10 Dec 2026).
GLOFAS_VERSION = "version_4_0"
# The same v4.0 system for issues from 9 Dec 2026, when v5.0 became operational: the form of
# 14 Dec 2026 splits v4.0 by issue date, version_4_0 to 8 Dec and version_4_0_legacy from 9 Dec
# ("produced for 10 months"), one version per request. Its files are named
# data_version-4.0-expver4_*.nc, and differ from the v5.0 files (11 Dec issue, checked 15 Dec).
GLOFAS_V4_LEGACY = "version_4_0_legacy"
GLOFAS_V4_LEGACY_FROM = date(2026, 12, 9)
# Requested as well, for information only (monitoring/run.evaluate_v5): never read by a trigger.
GLOFAS_V5 = "version_5_0"


def v4_version(issue: date) -> str:
    """The name EWDS gives GloFAS v4.0 for this issue (GLOFAS_VERSION or GLOFAS_V4_LEGACY)."""
    return GLOFAS_V4_LEGACY if issue >= GLOFAS_V4_LEGACY_FROM else GLOFAS_VERSION


GLOFAS_CONSTRAINTS = (
    "https://ewds.climate.copernicus.eu/api/catalogue/v1/collections/cems-glofas-forecast/"
    "constraints.json"
)


def glofas_last_issue(version: str | tuple[str, ...] = GLOFAS_VERSION) -> date | None:
    """The last issue the EWDS request form lists for `version`, or for any of several (public
    catalogue, no login): each constraint entry allows every year x month x day it names. On
    11 Dec 2026, 8 Dec for version_4_0 and 9 Dec for version_5_0; on 15 Dec, 11 Dec for
    version_4_0_legacy. The form lags what EWDS serves by a day or more. None if no entry
    names the version."""
    import requests

    r = requests.get(GLOFAS_CONSTRAINTS, timeout=60, headers={"User-Agent": "python-client"})
    r.raise_for_status()
    names = {version} if isinstance(version, str) else set(version)
    last = None
    for e in r.json():
        if not names & set(e.get("system_version", [])):
            continue
        for y in e.get("year", []):
            for m in e.get("month", []):
                for d in e.get("day", []):
                    try:
                        t = date(int(y), int(m), int(d))
                    except ValueError:  # 31 Nov
                        continue
                    last = t if last is None or t > last else last
    return last


def glofas_file_versions(path: Path) -> set[str]:
    """The GloFAS versions a delivered zip names: {"4.0"} for data_version-4.0_control.nc and
    data_version-4.0_perturbed.nc (version_4_0, form of 10 Dec 2026) and for
    data_version-4.0-expver4_control.nc (version_4_0_legacy, 15 Dec); empty if no name
    carries one."""
    import re

    pattern = r"_version-(\d+(?:\.\d+)+)[-_.]"
    with zipfile.ZipFile(path) as z:
        return {m.group(1) for n in z.namelist() if (m := re.search(pattern, n))}


def glofas_request(
    issue: date, nudge: int = 0, hours: list[int] | None = None, version: str | None = None
) -> dict:
    """`nudge` moves the east edge by 0.001 deg per retry: EWDS caches a partial issue (members
    still being published) and serves it back to identical requests for hours (Somalia,
    12 Oct 2026); a different area forces a fresh product. The grid is unchanged. The keys are
    the form of 10 Dec 2026: the 8 Dec issue asked this way is identical, value for value, to
    the same issue asked on the old form the day before. `version` defaults to the v4.0 name
    for the issue (v4_version)."""
    n, w, s, e = GLOFAS_AREA
    return {
        "system_version": [version or v4_version(issue)],
        "forcing": ["ecmwf_ifs"],
        "product_type": ["control_forecast", "ensemble_perturbed_forecasts"],
        "timespan": ["time_mean"],
        "variable": ["average_river_discharge_in_the_last_24_hours"],
        "year": [f"{issue:%Y}"],
        "month": [f"{issue:%m}"],
        "day": [f"{issue:%d}"],
        "leadtime_hour": [str(h) for h in (hours or GLOFAS_LEAD_HOURS)],
        "data_format": "netcdf",
        "download_format": "zip",
        "area": [n, w, s, round(e + 0.001 * nudge, 3)],
    }


def download_glofas(
    issue: date,
    out: Path,
    nudge: int = 0,
    deadline: datetime | None = None,
    poll: int = 60,
    version: str | None = None,
) -> Path:
    """One forecast issue to `out` (a zip of netCDFs). Submits, then polls EWDS until it delivers
    or `deadline` (UTC) passes; at the deadline the request is deleted, so it does not hold the
    account's one-at-a-time queue, and TimeoutError is raised. A request EWDS refuses (400 while
    the issue is not published yet) raises at submission."""
    from src.datasources.glofas import _client

    out.parent.mkdir(parents=True, exist_ok=True)
    # Few, short retries: the client's defaults (500 retries, up to 120 s apart) would hold one
    # call through an EWDS outage for hours, past the deadline and the task timeout.
    client = _client(wait_until_complete=False, retry_max=5, sleep_max=30)
    remote = client.retrieve("cems-glofas-forecast", glofas_request(issue, nudge, version=version))
    done = False
    try:
        while True:
            try:
                remote.update()
                status = remote.status
            except Exception as err:  # noqa: BLE001 - a status blip must not cost the queue place
                print(f"GloFAS: status check failed ({type(err).__name__}); polling on")
                status = None
            if status == "successful":
                remote.download(str(out))
                done = True
                return out
            if status in ("failed", "rejected", "dismissed"):
                raise RuntimeError(f"EWDS request {status}")
            if deadline is not None and datetime.now(UTC) >= deadline:
                raise TimeoutError(
                    f"EWDS had not delivered the {issue} issue by {deadline:%H:%M} UTC"
                )
            time.sleep(poll)
    finally:
        if not done:  # never leave a request in the account's one-at-a-time queue
            try:
                remote.delete()
            except Exception as err:  # noqa: BLE001 - best effort
                print(f"GloFAS: could not delete the abandoned request ({type(err).__name__})")


def open_glofas(path: Path) -> xr.DataArray:
    """Discharge as (issue, member, lead_day, lat, lon), lat descending. Control is member 0;
    lead_day n is the step ending n days after the issue's 00 UTC."""
    parts = []
    with zipfile.ZipFile(path) as z, tempfile.TemporaryDirectory() as tmp:
        for name in z.namelist():
            if not name.endswith(".nc"):
                continue
            nc = Path(z.extract(name, tmp))
            with xr.open_dataset(nc) as ds:
                var = next(v for v in ds.data_vars if "dis" in v)
                da = ds[var].load()
            if "number" not in da.dims:
                da = da.expand_dims(number=[0])
            parts.append(da)
    da = xr.concat(parts, dim="number")
    lead = next(d for d in da.dims if d in ("forecast_period", "step", "leadtime"))
    if "forecast_reference_time" not in da.dims:
        da = da.expand_dims("forecast_reference_time")
    da = da.squeeze(
        [
            d
            for d in da.dims
            if d not in ("number", lead, "forecast_reference_time", "latitude", "longitude")
        ]
    )
    days = (pd.to_timedelta(da[lead].values) / pd.Timedelta(days=1)).astype(int)
    issues = pd.to_datetime(da.forecast_reference_time.values).normalize()
    da = da.assign_coords({lead: days, "forecast_reference_time": issues})
    da = da.rename(
        {
            lead: "lead_day",
            "number": "member",
            "forecast_reference_time": "issue",
            "latitude": "lat",
            "longitude": "lon",
        }
    )
    da = da.drop_vars([c for c in da.coords if c not in da.dims])
    return da.sortby("lat", ascending=False).transpose("issue", "member", "lead_day", "lat", "lon")
