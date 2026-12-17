"""Tests for the daily trigger monitor (monitoring/), on synthetic data: no network, no blob.

Each rule is checked for met, not met, the edge of its window and missing data (which must read
as "not evaluated", never as "not met"); the email modes are checked against the real
ocha-relay API with a fake client, so nothing is sent.

Run:  uv run pytest tests/test_monitoring.py -q
"""

from __future__ import annotations

import inspect
import re
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import ClassVar

import numpy as np
import pandas as pd
import pytest
import rasterio
import xarray as xr

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from monitoring import daily, feeds, notify
from monitoring import evaluate as ev
from monitoring import run as R

ISSUE = pd.Timestamp("2026-11-19")


@pytest.fixture(autouse=True)
def season_starts_on_the_issue_day(monkeypatch):
    """The test seasons hold a few days of November 2026: no year-specific start (the 2026
    season counts from 16 November). Tests of that rule set their own."""
    monkeypatch.setattr(notify, "SEASON_START_BY_YEAR", {})


@pytest.fixture(autouse=True)
def v4_archive_unknown(monkeypatch):
    """No EWDS catalogue in tests: the v4.0 archive dates read as unknown. Tests set their own."""
    monkeypatch.setattr(R, "v4_archived_to", lambda: None)


def state(x):
    """True / False / None from a `met` cell (numpy booleans included)."""
    return None if x is None or (isinstance(x, float) and np.isnan(x)) else bool(x)


# --- helpers ------------------------------------------------------------------------------------


def forecast(values_by_step: dict[int, np.ndarray], steps: int = 6, shape=(3, 3)) -> xr.DataArray:
    """(member, lead_day, lat, lon) with 51 members; values_by_step[step] is a (51,) array put
    in cell (1, 1); every other value is 1.0."""
    data = np.ones((ev.N_MEMBERS, steps, *shape))
    for k, v in values_by_step.items():
        data[:, k - 1, 1, 1] = v
    lat = np.array([2.025, 1.975, 1.925])
    lon = np.array([33.925, 33.975, 34.025])
    return xr.DataArray(
        data,
        dims=("member", "lead_day", "lat", "lon"),
        coords={
            "member": np.arange(51),
            "lead_day": np.arange(1, steps + 1),
            "lat": lat,
            "lon": lon,
        },
    )


def members_over(n: int, level: float, above: float = 2.0, below: float = 0.5) -> np.ndarray:
    """n of 51 members at `level * above`, the rest at `level * below`."""
    v = np.full(ev.N_MEMBERS, level * below)
    v[:n] = level * above
    return v


UNITS = pd.DataFrame(
    [
        dict(level=2, pcode="UG1", name="District A", district="A", threshold=10.0, cells=[4]),
        dict(level=4, pcode="UG1a", name="Sub A1", district="A", threshold=10.0, cells=[4, 5]),
        dict(level=2, pcode="UG2", name="District B", district="B", threshold=10.0, cells=[0]),
    ]
)


# --- Teso: the IBF portal rule -----------------------------------------------------------------


def test_teso_met_at_60_percent_on_the_last_step():
    q = forecast({6: members_over(31, 10.0)})  # 31/51 = 61 %, at the 144 h step
    t = ev.teso(q, UNITS, ISSUE).set_index("place")
    assert t.loc["A", "met"] and t.loc["A", "value"] == pytest.approx(31 / 51)
    assert not t.loc["B", "met"]


def test_teso_not_met_below_60_percent():
    q = forecast({3: members_over(30, 10.0)})  # 30/51 = 59 %
    assert not ev.teso(q, UNITS, ISSUE).met.any()


def test_teso_counts_members_strictly_above_the_level():
    q = forecast({2: np.full(ev.N_MEMBERS, 10.0)})  # every member exactly at the level
    assert ev.teso(q, UNITS, ISSUE).set_index("place").loc["A", "value"] == 0


def test_teso_ignores_steps_after_144_h():
    q = forecast({7: members_over(51, 10.0)}, steps=7)
    assert not ev.teso(q, UNITS, ISSUE).met.any()


def test_teso_refuses_a_forecast_short_of_144_h():
    with pytest.raises(ValueError):
        ev.teso(forecast({}, steps=5), UNITS, ISSUE)


# --- Elgon T2: households in cells over their level ----------------------------------------------

CELLS = pd.DataFrame(
    [
        dict(district="D1", lat=1.975, lon=33.975, households=700.0, level=10.0),
        dict(district="D1", lat=1.975, lon=34.025, households=500.0, level=10.0),
    ]
)
CFG = {  # made-up parameters: the real ones live only in the private config
    "districts": ["D1", "D2"],
    "rain_mm": 60.0,
    "antecedent_pctl": 70.0,
    "t2": {"households": 800},
}


def test_t2_met_when_enough_households_are_in_cells_over_their_level():
    data = forecast({}).values.copy()
    data[:40, 2, 1, 1] = 20.0  # 40/51 members over the level at step 3, both cells
    data[:40, 2, 1, 2] = 20.0
    q = forecast({}).copy(data=data)
    t = ev.elgon_t2(q, CELLS, CFG, ISSUE).set_index("place")
    assert t.loc["D1", "met"] and t.loc["D1", "value"] == 1200
    assert t.loc["D1", "detail"] == "2 of 2 river cells forecast above their flood level on 21 Nov"
    assert t.loc["D2", "detail"] == "no households in the mapped extent"


def test_t2_detail_with_no_cell_over_names_the_window_not_a_day():
    t = ev.elgon_t2(forecast({}), CELLS, CFG, ISSUE).set_index("place")
    assert t.loc["D1", "detail"] == (
        "0 of 2 river cells forecast above their flood level, 19 to 23 Nov"
    )
    assert ev.step_days(pd.Timestamp("2026-11-29"), 5) == "29 Nov to 3 Dec"
    assert ev.area_name("Labori", 4) == "Labori sub-county"
    assert ev.area_name("Amuria Town Council", 4) == "Amuria Town Council"
    assert ev.area_name("Soroti Municipality", 3) == "Soroti Municipality"


def test_t2_cells_must_exceed_at_the_same_step():
    data = forecast({}).values.copy()
    data[:40, 1, 1, 1] = 20.0  # first cell at step 2 only
    data[:40, 3, 1, 2] = 20.0  # second cell at step 4 only
    q = forecast({}).copy(data=data)
    assert not ev.elgon_t2(q, CELLS, CFG, ISSUE).met.any()


def test_t2_ignores_the_144_h_step():
    data = forecast({}).values.copy()
    data[:, 5, 1, 1:3] = 20.0  # every member, both cells, but only at 144 h
    assert not ev.elgon_t2(forecast({}).copy(data=data), CELLS, CFG, ISSUE).met.any()


# --- Elgon T3: 72-hour rain and soil moisture -----------------------------------------------------

HIST = pd.DataFrame({"pcode": "P1", "mean": np.arange(100.0)})  # value v sits at percentile v+1


def rain(mm: float) -> pd.DataFrame:
    return pd.DataFrame([dict(pcode="P1", district="D1", model="gfs_seamless", mm_72h=mm)])


def soil(v: float) -> pd.DataFrame:
    return pd.DataFrame([dict(pcode="P1", mean=v, date=ISSUE - pd.Timedelta(days=1))])


def test_t3_met_needs_both_rain_and_wet_soil():
    assert state(ev.elgon_t3(rain(60.0), soil(90.0), HIST, CFG, ISSUE).met.iloc[0]) is True
    assert state(ev.elgon_t3(rain(59.9), soil(90.0), HIST, CFG, ISSUE).met.iloc[0]) is False
    assert state(ev.elgon_t3(rain(150.0), soil(50.0), HIST, CFG, ISSUE).met.iloc[0]) is False


def test_t3_missing_soil_or_rain_is_not_evaluated():
    assert state(ev.elgon_t3(rain(150.0), None, HIST, CFG, ISSUE).met.iloc[0]) is None
    assert state(ev.elgon_t3(rain(np.nan), soil(90.0), HIST, CFG, ISSUE).met.iloc[0]) is None


# --- Karamoja / Adjumani rain, Adjumani lake -----------------------------------------------------

THR = pd.DataFrame(
    [
        dict(zone="karamoja", series="Abim", leg="rain", threshold=100.0),
        dict(zone="karamoja", series="Kotido", leg="rain", threshold=80.0),
        dict(zone="adjumani", series="Kyoga rise", leg="lake", threshold=1.5),
    ]
)
NAMES = {"P_ABIM": "Abim", "P_KOT": "Kotido"}


def test_rain_zone_met_at_the_threshold_and_missing_district_not_evaluated():
    cg = pd.DataFrame({"pcode": ["P_ABIM"], "mean": [100.0]})  # Kotido absent
    t = ev.rain_zone("karamoja", cg, THR, NAMES, ISSUE).set_index("place")
    assert state(t.loc["Abim", "met"]) is True
    assert state(t.loc["Kotido", "met"]) is None


def lake_passes(rise_m: float) -> pd.DataFrame:
    d = pd.date_range("2026-04-01", "2026-11-15", freq="10D")
    h = np.linspace(1035.0, 1035.0 + rise_m, len(d))
    return pd.DataFrame({"date": d, "height_m": h})


def test_lake_leg_met_and_not_met():
    assert state(ev.adjumani_lake(lake_passes(2.0), THR, ISSUE).met.iloc[0]) is True
    assert state(ev.adjumani_lake(lake_passes(0.5), THR, ISSUE).met.iloc[0]) is False


def test_lake_reads_only_passes_up_to_the_issue_day():
    p = lake_passes(2.0)
    p.loc[len(p)] = [pd.Timestamp("2026-12-30"), 1000.0]  # a pass after the issue day
    row = ev.adjumani_lake(p, THR, ISSUE).iloc[0]
    assert state(row.met) is True and row.source_date <= "2026-11-19"


# --- zone status, waiting, email ----------------------------------------------------------------


def day_table(met_values: dict[str, list]) -> pd.DataFrame:
    rows = []
    for z, vals in met_values.items():
        for m in vals:
            rows.append(
                dict(
                    zone=z,
                    trigger=f"{z} trigger",
                    place="x",
                    value=1.0,
                    threshold=2.0,
                    unit="m",
                    met=m,
                    detail="no data" if m is None else "",
                    source="GloFAS" if m is None else "test",
                    source_date="2026-11-19",
                )
            )
    df = ev.frame(rows)
    df.insert(0, "issue_date", ISSUE)
    return df


def test_zone_summary_met_incomplete_not_met():
    day = day_table(
        {
            "teso_kyoga": [None, False],
            "elgon": [True, None],
            "karamoja": [False],
            "adjumani": [False],
        }
    )
    s = R.zone_summary(day).set_index("zone").status
    assert s.to_dict() == {
        "teso_kyoga": "incomplete",
        "elgon": "met",
        "karamoja": "not met",
        "adjumani": "not met",
    }


def test_daily_waits_only_for_the_same_day_forecasts():
    day = day_table(
        {"teso_kyoga": [None], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    )
    assert daily.waiting_for(day) == {"GloFAS"}


def test_headline_never_says_not_met_when_a_zone_was_not_evaluated():
    day = day_table(
        {"teso_kyoga": [None], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    )
    subject, _ = notify.render(day, day, "chart.png")
    assert "not fully evaluated" in subject and "Teso" in subject
    met = day_table(
        {"teso_kyoga": [False], "elgon": [True], "karamoja": [False], "adjumani": [False]}
    )
    # a partner-led zone is only provisionally met; ours is met; both are named apart
    assert "| Provisionally met: Mount Elgon" in notify.render(met, met, "chart.png")[0]
    ours = day_table(
        {"teso_kyoga": [False], "elgon": [False], "karamoja": [True], "adjumani": [False]}
    )
    assert notify.render(ours, ours, "chart.png")[0].endswith("| Trigger met: Karamoja")
    both = day_table(
        {"teso_kyoga": [True], "elgon": [True], "karamoja": [True], "adjumani": [False]}
    )
    assert notify.render(both, both, "chart.png")[0].endswith(
        "| Trigger met: Karamoja; provisionally met: Teso / Lake Kyoga, Mount Elgon"
    )
    table = notify.results_html(both)
    assert table.count(">MET<") == 1 and table.count(">provisionally met<") == 2
    season = notify.season_html(both)
    assert season.count(">first met ") == 1 and season.count(">first provisionally met ") == 2


def test_env_flags_are_strict(monkeypatch):
    monkeypatch.setenv("DRY_RUN", "maybe")
    with pytest.raises(ValueError):
        notify.env_flag("DRY_RUN", True)
    monkeypatch.delenv("DRY_RUN")
    assert notify.env_flag("DRY_RUN", True) is True


class FakeClient:
    calls: ClassVar[list] = []
    delivered = 1

    @classmethod
    def from_env(cls):
        return cls()

    def upload_media(self, data, filename="image.png"):
        FakeClient.calls.append(("upload", type(data), filename))
        return "https://example.invalid/chart.png"

    def create_campaign(self, *, name, subject, body, list_ids=None, template_id=8):
        FakeClient.calls.append(("create", name, subject, list_ids))
        FakeClient.last_body = body
        return 1

    def send_campaign(self, campaign_id, *, skip_confirmation=False):
        FakeClient.calls.append(("send", campaign_id, skip_confirmation))

    def get_campaign(self, campaign_id):
        return {"sent": FakeClient.delivered, "to_send": 1, "status": "finished"}


@pytest.fixture
def fake_listmonk(monkeypatch, tmp_path):
    import ocha_relay.listmonk as lm

    FakeClient.calls = []
    FakeClient.delivered = 1
    FakeClient.last_body = None
    monkeypatch.setattr(lm, "ListmonkClient", FakeClient)
    monkeypatch.setattr(notify.time, "sleep", lambda s: None)
    monkeypatch.setattr(notify, "OUT_DIR", tmp_path)
    return FakeClient


def test_fake_client_matches_the_real_listmonk_api():
    from ocha_relay.listmonk import ListmonkClient

    for name in ("upload_media", "create_campaign", "send_campaign", "get_campaign"):
        real = set(inspect.signature(getattr(ListmonkClient, name)).parameters)
        fake = set(inspect.signature(getattr(FakeClient, name)).parameters)
        assert fake <= real, name
    assert inspect.signature(ListmonkClient.upload_media).parameters["data"].annotation in (
        bytes,
        "bytes",
    )


def test_dry_run_sends_nothing(monkeypatch, fake_listmonk):
    monkeypatch.delenv("DRY_RUN", raising=False)
    day = day_table(
        {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    )
    out = notify.send(day, day)
    assert out["sent"] is False and Path(out["html"]).exists() and fake_listmonk.calls == []


def test_test_send_goes_to_the_test_list_with_png_bytes(monkeypatch, fake_listmonk):
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("TEST_EMAIL", "true")
    monkeypatch.delenv("LISTMONK_LIST_ID", raising=False)
    day = day_table(
        {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    )
    out = notify.send(day, day)
    upload = next(c for c in fake_listmonk.calls if c[0] == "upload")
    create = next(c for c in fake_listmonk.calls if c[0] == "create")
    assert upload[1] is bytes
    assert create[3] == [103] and create[2].startswith("[TEST]") and create[1].startswith("[test]")
    assert out["test"] is True and out["delivered"] is True


def test_a_send_listmonk_does_not_deliver_is_flagged(monkeypatch, fake_listmonk):
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("TEST_EMAIL", "true")
    monkeypatch.delenv("LISTMONK_LIST_ID", raising=False)
    fake_listmonk.delivered = 0  # "finished" with nothing sent: the instance has done this
    day = day_table(
        {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    )
    out = notify.send(day, day)
    assert out["sent"] is True and out["delivered"] is False


def test_live_send_needs_a_list_and_a_test_never_reaches_it(monkeypatch, fake_listmonk):
    monkeypatch.setenv("DRY_RUN", "false")
    day = day_table(
        {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    )
    monkeypatch.setenv("TEST_EMAIL", "false")
    monkeypatch.delenv("LISTMONK_LIST_ID", raising=False)
    with pytest.raises(SystemExit):
        notify.send(day, day)
    monkeypatch.setenv("TEST_EMAIL", "true")
    monkeypatch.setenv("LISTMONK_LIST_ID", "103")
    monkeypatch.setenv("LISTMONK_TEST_LIST_ID", "103")
    with pytest.raises(SystemExit):
        notify.send(day, day)


# --- feeds: failure handling --------------------------------------------------------------------


def test_chirps_404_is_not_published_and_429_is_a_failure(monkeypatch):
    def boom(url):
        raise rasterio.errors.RasterioIOError("HTTP response code: 429")

    monkeypatch.setattr(feeds, "read_windowed_url", boom)
    monkeypatch.setattr(feeds.time, "sleep", lambda s: None)
    monkeypatch.setattr(feeds, "_http_status", lambda url: 404)
    assert feeds.chirps3_gefs(ISSUE.date(), None) is None
    monkeypatch.setattr(feeds, "_http_status", lambda url: 429)
    with pytest.raises(rasterio.errors.RasterioIOError):
        feeds.chirps3_gefs(ISSUE.date(), None)


def test_openmeteo_total_needs_all_72_hours(monkeypatch):
    import geopandas as gpd
    from shapely.geometry import box

    adm = gpd.GeoDataFrame(
        {"ADM2_PCODE": ["P1"], "ADM2_EN": ["D1"]}, geometry=[box(34.0, 1.0, 34.05, 1.05)]
    )
    hours = [1.0] * 71 + [None]
    resp = {
        "hourly": {"precipitation_gfs_seamless": hours, "precipitation_icon_global": [1.0] * 72}
    }
    monkeypatch.setattr(feeds, "_retry", lambda fn, **k: [resp])
    monkeypatch.setattr(feeds.time, "sleep", lambda s: None)
    out = feeds.openmeteo_72h(ISSUE.date(), adm).set_index("model")
    assert np.isnan(out.loc["gfs_seamless", "mm_72h"])
    assert out.loc["icon_global", "mm_72h"] == 72.0


def test_one_failing_source_does_not_stop_the_others():
    val, err = R._try("NASA GWM", lambda: (_ for _ in ()).throw(TimeoutError("down")))
    assert val is None and "NASA GWM failed" in err


class StuckRemote:
    """An EWDS request that never leaves the queue."""

    deleted = False
    status = "accepted"

    def update(self):
        pass

    def delete(self):
        StuckRemote.deleted = True


def test_glofas_wait_stops_at_the_deadline_and_frees_the_queue(monkeypatch, tmp_path):
    import src.datasources.glofas as g

    class Client:
        def retrieve(self, name, request):
            return StuckRemote()

    monkeypatch.setattr(g, "_client", lambda **kwargs: Client())
    past = datetime.now(UTC) - timedelta(minutes=1)
    with pytest.raises(TimeoutError):
        feeds.download_glofas(ISSUE.date(), tmp_path / "x.zip", deadline=past, poll=0)
    assert StuckRemote.deleted


# --- review fixes (24 Nov 2026) -----------------------------------------------------------------


def test_members_missing_at_a_later_step_are_not_counted_present():
    q = forecast({1: np.full(51, 5.0)})
    q[30:, 2] = np.nan  # 21 members missing at the third step only
    assert ev.members_present(q) == 30


def test_teso_detail_names_the_area_type_and_the_day_in_plain_words():
    q = forecast({6: members_over(31, 10.0)})  # 144 h step = 24 Nov; median member at 2x
    t = ev.teso(q, UNITS, ISSUE).set_index("place")
    a, b = t.loc["A", "detail"], t.loc["B", "detail"]
    assert a.endswith(", 24 Nov: median forecast 200% of the 1-in-5-year flow")
    assert "admin" not in a and "step" not in a and "share" not in a  # same place and day
    assert b == "District B district, 19 Nov: median forecast 10% of the 1-in-5-year flow"
    # the highest share and the highest median at different places or days: both named
    q = forecast({1: members_over(31, 10.0, above=1.1)})  # cell 4: 61 % over at step 1
    q[:30, 5, 1, 2] = 30.0  # cell 5 (Sub A1 only), step 6: 59 % over, median member at 3x
    a = ev.teso(q, UNITS, ISSUE).set_index("place").loc["A", "detail"]
    assert a == (
        "highest share: Sub A1 sub-county, 19 Nov; "
        "highest median forecast 300% of the 1-in-5-year flow: Sub A1 sub-county, 24 Nov"
    )
    assert ev.step_day(ISSUE, 1) == "19 Nov"  # the 24 h step is the issue day itself


def test_teso_tie_at_zero_names_the_district_nearest_its_level():
    q = forecast({})  # every member below the level everywhere
    q[:, :, 0, 0] = 9.0  # district B (cell 0) at 0.9 x the level; A stays at 0.1 x
    rows = ev.teso(q, UNITS, ISSUE)
    assert list(rows.place) == ["B", "A"]
    day = rows.assign(issue_date=ISSUE)
    row = notify.trigger_rows(day)[0]
    assert row["where"] == "B (closest)"


def test_nodata_soil_is_not_evaluated_never_the_0th_percentile():
    assert np.isnan(ev.soil_percentile(np.nan, HIST["mean"]))
    assert state(ev.elgon_t3(rain(150.0), soil(np.nan), HIST, CFG, ISSUE).met.iloc[0]) is None


def test_a_stale_lake_feed_is_not_evaluated():
    late = ISSUE + pd.Timedelta(days=ev.LAKE_MAX_AGE_DAYS + 5)
    row = ev.adjumani_lake(lake_passes(2.0), THR, late).iloc[0]
    assert state(row.met) is None and "stopped" in row.detail


def test_a_live_send_is_recorded_before_the_delivery_check(monkeypatch, fake_listmonk):
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("TEST_EMAIL", "false")
    monkeypatch.setenv("LISTMONK_LIST_ID", "999")
    monkeypatch.setenv("LISTMONK_TEST_LIST_ID", "5")

    def down(self, campaign_id):
        raise TimeoutError("listmonk slow")

    monkeypatch.setattr(fake_listmonk, "get_campaign", down)
    recorded = []
    day = day_table(
        {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    )
    out = notify.send(day, day, on_live_send=recorded.append)
    assert recorded and recorded[0]["list"] == 999 and recorded[0]["sent"] is True
    assert out["sent"] is True and out["delivered"] is False


def test_send_settings_fail_at_the_start(monkeypatch, fake_listmonk):
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("TEST_EMAIL", "true")
    monkeypatch.setenv("LISTMONK_TEST_LIST_ID", "abc")
    with pytest.raises(SystemExit):
        notify.check_config()
    monkeypatch.setenv("TEST_EMAIL", "false")
    monkeypatch.delenv("LISTMONK_LIST_ID", raising=False)
    with pytest.raises(SystemExit):
        notify.check_config()
    monkeypatch.setenv("DRY_RUN", "off")
    with pytest.raises(ValueError):
        notify.check_config()


class FailedRemote(StuckRemote):
    status = "failed"

    def delete(self):
        FailedRemote.deleted = True


def test_glofas_request_is_deleted_on_any_exit_but_success(monkeypatch, tmp_path):
    import src.datasources.glofas as g

    class Client:
        def retrieve(self, name, request):
            return FailedRemote()

    monkeypatch.setattr(g, "_client", lambda **kwargs: Client())
    FailedRemote.deleted = False
    with pytest.raises(RuntimeError):
        feeds.download_glofas(ISSUE.date(), tmp_path / "x.zip", poll=0)
    assert FailedRemote.deleted


def test_no_glofas_request_after_the_deadline(monkeypatch):
    monkeypatch.setattr(R, "_cached", lambda issue: None)
    monkeypatch.delenv("GLOFAS_OFFLINE", raising=False)
    old = (datetime.now(UTC) - timedelta(days=10)).date()
    monkeypatch.setattr(R, "_STARTED", datetime.now(UTC) - timedelta(hours=4))
    monkeypatch.setattr(
        feeds, "download_glofas", lambda *a, **k: pytest.fail("submitted after the deadline")
    )
    with pytest.raises(TimeoutError):
        R.glofas_issue(old)


def test_chirps_reader_sees_a_file_published_after_a_404(tmp_path):
    """GDAL caches a failed /vsicurl/ open per process; the reader must not."""
    import threading
    from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

    from rasterio.transform import from_origin

    from src.constants import UGA_BOX
    from src.datasources.chirps_gefs import read_windowed_url

    class Ranged(SimpleHTTPRequestHandler):
        def __init__(self, *a, **k):
            super().__init__(*a, directory=str(tmp_path), **k)

        def log_message(self, *a):
            pass

        def do_GET(self):
            path = Path(self.translate_path(self.path))
            if not path.is_file():
                self.send_error(404)
                return
            data = path.read_bytes()
            rng = self.headers.get("Range")
            if rng:
                a, b = rng.split("=")[1].split("-")
                a, b = int(a), min(int(b or len(data) - 1), len(data) - 1)
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {a}-{b}/{len(data)}")
                chunk = data[a : b + 1]
            else:
                self.send_response(200)
                chunk = data
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers()
            self.wfile.write(chunk)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Ranged)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/c3g_test.tif"
    try:
        with pytest.raises(rasterio.errors.RasterioIOError):
            read_windowed_url(url, attempts=1)
        x0, y0, x1, y1 = UGA_BOX
        w, h = int((x1 - x0) / 0.5) + 2, int((y1 - y0) / 0.5) + 2
        with rasterio.open(
            tmp_path / "c3g_test.tif",
            "w",
            driver="GTiff",
            width=w,
            height=h,
            count=1,
            dtype="float32",
            crs="EPSG:4326",
            transform=from_origin(x0 - 0.5, y1 + 0.5, 0.5, 0.5),
        ) as ds:
            ds.write(np.full((1, h, w), 7.0, dtype="float32"))
        arr, _, _ = read_windowed_url(url, attempts=1)
        assert np.nanmax(arr) == 7.0
    finally:
        srv.shutdown()


class BlipRemote(StuckRemote):
    """Status polls fail twice, then the request completes."""

    polls = 0
    downloaded = False

    def update(self):
        BlipRemote.polls += 1
        if BlipRemote.polls <= 2:
            raise ConnectionError("EWDS blip")
        self.status = "successful"

    def download(self, target):
        BlipRemote.downloaded = True
        Path(target).write_bytes(b"x")

    def delete(self):
        BlipRemote.deleted = True


def test_a_status_blip_keeps_the_glofas_request(monkeypatch, tmp_path):
    import src.datasources.glofas as g

    class Client:
        def retrieve(self, name, request):
            return BlipRemote()

    monkeypatch.setattr(g, "_client", lambda **kwargs: Client())
    BlipRemote.polls, BlipRemote.deleted, BlipRemote.downloaded = 0, False, False
    feeds.download_glofas(ISSUE.date(), tmp_path / "x.zip", poll=0)
    assert BlipRemote.downloaded and not BlipRemote.deleted


def test_a_rerun_keeps_a_stored_reading_it_cannot_evaluate(monkeypatch):
    stored = day_table({"teso_kyoga": [True], "elgon": [None, None, False]})
    new = day_table({"teso_kyoga": [None], "elgon": [False]})
    monkeypatch.setattr(R, "blob_exists", lambda blob: True)
    monkeypatch.setattr(daily.stratus, "load_parquet_from_blob", lambda blob, stage: stored)
    out = daily.keep_fuller(new, "x")
    assert state(out[out.zone == "teso_kyoga"].met.iloc[0]) is True  # stored MET kept
    assert [state(x) for x in out[out.zone == "elgon"].met] == [False]  # new reading wins


# --- GloFAS version guard, GEFS control rain, email tables (25 Nov 2026) -------------------------


def test_gefs_index_picks_the_six_hour_accumulation():
    idx = (
        "17:9000:d=2026112400:TMP:2 m above ground:12 hour fcst:ENS=low-res ctl\n"
        "18:9757669:d=2026112400:APCP:surface:6-12 hour acc fcst:ENS=low-res ctl\n"
        "19:9800000:d=2026112400:TCDC:entire atmosphere:12 hour fcst:ENS=low-res ctl\n"
    )
    assert feeds._apcp_range(idx, 12) == (9757669, 9799999)
    with pytest.raises(ValueError):
        feeds._apcp_range(idx, 18)


def test_t3_on_one_model_keeps_the_plain_label():
    r = rain(150.0).assign(model="gefs_c00")
    row = ev.elgon_t3(r, soil(90.0), HIST, CFG, ISSUE).iloc[0]
    assert row.trigger == CFG.get("t3", {}).get("short", "partner T3")
    assert row.source.startswith("GEFS control")


def fake_inputs():
    from types import SimpleNamespace

    return SimpleNamespace(
        cfg=CFG,
        units=UNITS,
        cells=CELLS,
        elgon_adm=pd.DataFrame({"ADM2_PCODE": ["P1"], "ADM2_EN": ["D1"]}),
        polys=None,
        thr=THR,
        name_of=NAMES,
        soil_hist=HIST,
        passes=lake_passes(0.5),
    )


@pytest.fixture
def quiet_feeds(monkeypatch):
    monkeypatch.setattr(
        feeds, "gefs_c00_72h", lambda issue, adm: rain(10.0).assign(model="gefs_c00")
    )
    monkeypatch.setattr(feeds, "cpc_soil_latest", lambda issue, polys: soil(50.0))
    monkeypatch.setattr(
        feeds,
        "chirps3_gefs",
        lambda issue, polys: pd.DataFrame({"pcode": ["P_ABIM"], "mean": [1.0]}),
    )


def test_a_v4_no_longer_served_skips_glofas_and_is_not_waited_for(monkeypatch, quiet_feeds):
    monkeypatch.setattr(R, "_VERSIONS", None)
    monkeypatch.setattr(feeds, "glofas_versions", lambda: {"version_5_0": "Operational"})
    monkeypatch.setattr(R, "glofas_issue", lambda issue: pytest.fail("GloFAS requested"))
    day = R.evaluate_issue(ISSUE.date(), fake_inputs(), live=True)
    g = day[day.source == "GloFAS version"]
    assert set(g.zone) == {"teso_kyoga", "elgon"} and g.met.isna().all()
    assert "no longer serves GloFAS v4.0" in g.detail.iloc[0]
    assert daily.waiting_for(day) == set()  # nothing to wait for: the email goes out
    assert "no longer serves" in R.glofas_version_status()


def test_v4_as_a_legacy_version_is_still_requested(monkeypatch):
    # the EWDS form of 14 Dec 2026: v4.0 named by issue date, version_4_0 to 8 Dec 2026 and
    # version_4_0_legacy from 9 Dec
    monkeypatch.setattr(R, "_VERSIONS", None)
    monkeypatch.setattr(
        feeds,
        "glofas_versions",
        lambda: {
            "version_5_0": "Version 5.0",
            "version_4_0": "Version 4.0",
            "version_4_0_legacy": "Version 4.0 legacy",
        },
    )
    assert R.glofas_v4_gone(date(2026, 12, 8)) is False
    assert R.glofas_v4_gone(date(2026, 12, 15)) is False
    assert R.glofas_version_status(date(2026, 12, 15)) == (
        "GloFAS forecasts: v4.0, still served by EWDS alongside v5.0 (checked today)"
    )


def test_v4_is_gone_for_an_issue_whose_v4_name_the_form_drops(monkeypatch):
    # the form of 10 Dec 2026 had no version_4_0_legacy: v4.0 for 9 Dec on was not offered
    monkeypatch.setattr(R, "_VERSIONS", {"version_5_0": "Operational", "version_4_0": "Legacy"})
    assert R.glofas_v4_gone(date(2026, 12, 8)) is False
    assert R.glofas_v4_gone(date(2026, 12, 9)) is True


def test_the_v4_name_follows_the_issue_date():
    assert feeds.v4_version(date(2026, 12, 8)) == "version_4_0"
    assert feeds.v4_version(date(2026, 12, 9)) == "version_4_0_legacy"
    assert feeds.glofas_request(date(2026, 11, 19))["system_version"] == ["version_4_0"]
    assert feeds.glofas_request(date(2026, 12, 11))["system_version"] == ["version_4_0_legacy"]
    v5 = feeds.glofas_request(date(2026, 12, 11), version=feeds.GLOFAS_V5)
    assert v5["system_version"] == ["version_5_0"]


@pytest.mark.parametrize(
    "widget, want",
    [
        (  # the form of 10 Dec 2026: versions in labelled groups
            {
                "groups": [
                    {"label": "Operational", "values": ["version_5_0"]},
                    {"label": "Legacy versions", "values": ["version_4_0"]},
                ]
            },
            {"version_5_0": "Operational", "version_4_0": "Legacy versions"},
        ),
        (  # the form of 14 Dec 2026: no groups, a label per version
            {
                "values": ["version_5_0", "version_4_0", "version_4_0_legacy"],
                "labels": {
                    "version_5_0": "Version 5.0",
                    "version_4_0_legacy": "Version 4.0 legacy",
                },
            },
            {
                "version_5_0": "Version 5.0",
                "version_4_0": "",
                "version_4_0_legacy": "Version 4.0 legacy",
            },
        ),
    ],
)
def test_the_versions_are_read_from_either_form(monkeypatch, widget, want):
    import src.datasources.glofas as g

    form = [{"name": "product_type"}, {"name": "system_version", "details": widget}]
    collection = type("C", (), {"form": form})()
    client = type("Cl", (), {"get_collection": lambda self, name: collection})()
    monkeypatch.setattr(g, "_client", lambda **k: type("W", (), {"client": client})())
    assert feeds.glofas_versions() == want


def test_a_two_digit_version_counts_as_newer(monkeypatch):
    monkeypatch.setattr(R, "_VERSIONS", None)
    monkeypatch.setattr(
        feeds,
        "glofas_versions",
        lambda: {"version_10_0": "Operational", "version_4_0": "Legacy", "version_4_0_legacy": ""},
    )
    assert "alongside v10.0" in R.glofas_version_status()


def test_a_failed_version_check_is_not_a_version_change(monkeypatch):
    monkeypatch.setattr(R, "_VERSIONS", None)

    def down():
        raise ConnectionError("catalogue down")

    monkeypatch.setattr(feeds, "glofas_versions", down)
    assert R.glofas_v4_gone() is False
    assert "NOT checked" in R.glofas_version_status()
    # not cached: the next call checks again and sees the change
    monkeypatch.setattr(feeds, "glofas_versions", lambda: {"version_5_0": "Operational"})
    assert R.glofas_v4_gone() is True


def test_a_form_without_versions_is_a_failed_check(monkeypatch):
    monkeypatch.setattr(R, "_VERSIONS", None)
    monkeypatch.setattr(feeds, "glofas_versions", dict)
    assert R.glofas_v4_gone() is False and R._VERSIONS is None


def test_no_glofas_download_once_v4_is_gone_replays_included(monkeypatch):
    monkeypatch.setattr(R, "_cached", lambda issue: None)
    monkeypatch.delenv("GLOFAS_OFFLINE", raising=False)
    monkeypatch.setattr(R, "_VERSIONS", {"version_5_0": "Operational"})
    monkeypatch.setattr(R, "glofas_deadline", lambda issue: datetime.now(UTC) + timedelta(hours=1))
    monkeypatch.setattr(feeds, "download_glofas", lambda *a, **k: pytest.fail("downloaded"))
    with pytest.raises(RuntimeError):
        R.glofas_issue(ISSUE.date())


def test_the_glofas_request_names_v4_on_the_new_form():
    req = feeds.glofas_request(ISSUE.date())
    assert req["system_version"] == ["version_4_0"]
    assert req["variable"] == ["average_river_discharge_in_the_last_24_hours"]
    assert req["forcing"] == ["ecmwf_ifs"] and req["timespan"] == ["time_mean"]
    assert "hydrological_model" not in req


def test_email_escapes_text():
    day = day_table(
        {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    )
    day.loc[0, "detail"] = "a <b> & c"
    _, body = notify.render(day, day, "chart.png", "GloFAS v4 <ok>")
    assert "a &lt;b&gt; &amp; c" in body and "GloFAS v4 &lt;ok&gt;" in body


def test_email_tables_for_a_met_day_and_a_day_with_gaps():
    met = day_table(
        {"teso_kyoga": [False], "elgon": [True], "karamoja": [None], "adjumani": [False]}
    )
    _, body = notify.render(met, met, "chart.png")
    assert body.count("<table") == 3  # the note on the grey zones, season, today's results
    assert ">provisionally met<" in body and ">not evaluated<" in body
    assert "Days met" in body and "Today's results" in body


def test_email_colours_met_red_not_met_green_gaps_yellow():
    assert "#c62828" in notify._MET and "#c8e6c9" in notify._NOT_MET
    assert "#ffe08a" in notify._GAP
    assert len({notify._MET, notify._NOT_MET, notify._GAP, notify._SEASON_MET}) == 4
    assert "#ffffff" not in notify._SEASON_MET  # an earlier met day is not drawn as an alert
    met = {"teso_kyoga": [False], "elgon": [True], "karamoja": [None], "adjumani": [False, None]}
    day = day_table(met)
    prev = day_table(met | {"elgon": [False]})
    prev["issue_date"] = ISSUE - pd.Timedelta(days=1)
    _, body = notify.render(day, pd.concat([prev, day]), "chart.png")
    season, today = body.split("Today's results")

    def season_cell(zone, style, state):
        label = re.escape(notify.ZONE_LABEL[zone])
        cell = re.escape(f"</td><td style='{notify._TD};{style}'>{state}")
        return re.search(f">{label}(<br><span[^>]*>[^<]*</span>)?{cell}", season) is not None

    def today_cell(zone, style, state):
        nw = "border-bottom:none" + ("" if "(" in state else ";white-space:nowrap")
        cell = f"{zone} trigger</td><td style='{notify._TD};{nw};{style}'>{state}<"
        return cell in today

    assert season_cell("teso_kyoga", notify._NOT_MET, "not met<")
    assert season_cell("elgon", notify._SEASON_MET, "first provisionally met")
    assert season_cell("karamoja", notify._GAP, "not evaluated<")
    # evaluated on both days, but a place was missing each day: never green, and says why
    assert season_cell("adjumani", notify._GAP, "not met<")
    assert (
        "not met<br><span style='font-size:11px;font-weight:normal'>readings missing for"
        " 18 to 19 November<" in season
    )
    assert season.count("readings missing for") == 1  # not on green or "not evaluated"

    assert today_cell("teso_kyoga", notify._NOT_MET, "not met")
    assert today_cell("elgon", notify._MET, "provisionally met")
    assert today_cell("karamoja", notify._GAP, "not evaluated")
    assert today_cell("adjumani", notify._GAP, "not met (1 of 2 places not evaluated)")


def test_email_reading_takes_result_colour_threshold_italic():
    day = day_table(
        {
            "teso_kyoga": [False],
            "elgon": [True, False],
            "karamoja": [None],
            "adjumani": [False, None],
        }
    )
    # a second trigger, not met although its reading is over the threshold (Elgon T3: rain
    # over, soil too dry); and a reading that rounds to its threshold
    t3 = day.zone.eq("elgon") & day.met.eq(False)
    day.loc[t3, ["trigger", "value"]] = ["elgon t3 trigger", 3.0]
    rain = day.zone.eq("teso_kyoga")
    day.loc[rain, ["value", "threshold", "unit"]] = [39.7, 40.2, "mm in 5 days"]
    today = notify.render(day, day, "chart.png")[1].split("Today's results")[1]

    row = re.compile(
        r"<td style='[^']*'>(?P<trigger>[^<]*)</td>"
        r"<td style='[^']*?;(?:border-bottom:none;white-space:nowrap|border-bottom:none);"
        r"(?P<st>[^']*)'>(?P<state>[^<]*)</td>"
        r"<td style='[^']*'>[^<]*</td>"
        r"<td style='[^']*white-space:nowrap;(?P<rst>[^']*)'>(?P<reading>[^<]*)</td>"
        r"<td style='[^']*white-space:nowrap;(?P<tst>[^']*)'>(?P<threshold>[^<]*)</td>"
    )
    rows = {m["trigger"]: m.groupdict() for m in row.finditer(today)}
    assert set(rows) == {
        "teso_kyoga trigger",
        "elgon trigger",
        "elgon t3 trigger",
        "karamoja trigger",
        "adjumani trigger",
    }
    # Teso and Elgon are partner-led: their unfilled cells are grey
    expected = {
        "teso_kyoga trigger": ("not met", notify._NOT_MET, notify._NOT_MET),
        "elgon trigger": ("provisionally met", notify._MET, notify._MET),
        "elgon t3 trigger": ("not met", notify._NOT_MET, notify._PARTNER),
        "karamoja trigger": ("not evaluated", notify._GAP, notify._GAP),
        "adjumani trigger": ("not met (1 of 2 places not evaluated)", notify._GAP, notify._GAP),
    }
    for trig, (state, st, rst) in expected.items():
        r = rows[trig]
        assert (r["state"], r["st"], r["rst"]) == (state, st, rst), trig
        grey = f";{notify._PARTNER}" if trig.split()[0] in notify.PARTNER_LED else ""
        assert r["tst"] == notify._THRESHOLD + grey, trig
    assert "font-style:italic" in notify._THRESHOLD
    assert rows["karamoja trigger"]["reading"] == "n/a"
    teso = rows["teso_kyoga trigger"]
    assert (teso["reading"], teso["threshold"]) == ("39.7 mm in 5 days", "40.2 mm in 5 days")


def test_partner_led_zones_are_grey_and_keep_their_result_colours(monkeypatch):
    assert set(notify.PARTNER_LED) == {"teso_kyoga", "elgon"}
    met = {"teso_kyoga": [False], "elgon": [True], "karamoja": [None], "adjumani": [False]}
    day = day_table(met)
    _, body = notify.render(day, day, "chart.png")
    note = body.split("Season so far")[0]
    assert "Teso / Lake Kyoga and Mount Elgon are in grey" in note
    assert (
        "the Uganda Red Cross Society (URCS) for Teso / Lake Kyoga and FAO for Mount Elgon" in note
    )
    assert "for information only" in note
    assert "should be confirmed with that zone's organisation" in note
    assert "Paler lines: zones shown for information." in body

    results, season = notify.results_html(day), notify.season_html(day)

    def at(html, zone):
        return html.index(f">{notify.ZONE_LABEL[zone]}<")

    def rows_of(html, zone):
        """The table rows from zone's first cell up to the next zone's, whatever the order."""
        start = html.rindex("<tr>", 0, at(html, zone))
        after = [at(html, z) for z in notify.ZONE_LABEL if at(html, z) > start]
        nxt = min((i for i in after if i > at(html, zone)), default=None)
        end = len(html) - len("</table>") if nxt is None else html.rindex("<tr>", 0, nxt)
        return html[start:end]

    # the grey zones come last, in both tables
    for html in (results, season):
        order = sorted(notify.ZONE_LABEL, key=lambda z: at(html, z))
        assert order == ["karamoja", "adjumani", "teso_kyoga", "elgon"]

    for z in notify.ZONE_LABEL:
        for html in (results, season):
            grey = notify._PARTNER in rows_of(html, z)
            assert grey == (z in notify.PARTNER_LED), z
    # in a grey zone every cell is grey but the result and reading, which keep their colour
    coloured = (notify._MET, notify._NOT_MET, notify._GAP, notify._SEASON_MET)
    for z in notify.PARTNER_LED:
        for html in (results, season):
            for style in re.findall(r"<td[^>]* style='([^']*)'", rows_of(html, z)):
                assert notify._PARTNER in style or style.endswith(coloured), (z, style)
    elgon = rows_of(results, "elgon")
    # the result cell is not greyed, and says provisionally met
    assert f"white-space:nowrap;{notify._MET}'>provisionally met<" in elgon
    assert f"white-space:nowrap;{notify._MET}'>" in elgon  # nor the reading
    assert "confirm with FAO" in elgon and "confirm with URCS" in rows_of(season, "teso_kyoga")

    # the other zones' rows are unchanged by the partner styling
    monkeypatch.setattr(notify, "PARTNER_LED", {})
    for html, before in ((results, notify.results_html(day)), (season, notify.season_html(day))):
        assert notify._PARTNER not in before
        for z in ("karamoja", "adjumani"):
            assert rows_of(html, z) == rows_of(before, z), z
    _, plain = notify.render(day, day, "chart.png")
    assert "in grey" not in plain and "paler lines" not in plain


def test_chart_draws_partner_led_zones_pale_but_a_reading_at_threshold_in_full(
    monkeypatch, tmp_path
):
    day = day_table(
        {"teso_kyoga": [False], "elgon": [True], "karamoja": [False], "adjumani": [False]}
    )
    day.loc[day.zone.eq("elgon"), "value"] = 3.0  # 150 % of its threshold
    figs = []
    monkeypatch.setattr(notify.plt, "close", figs.append)
    notify.chart(day, tmp_path / "c.png")
    lines = figs[0].axes[0].get_lines()
    by_label = {ln.get_label(): ln for ln in lines}
    assert by_label["Mount Elgon (FAO)"].get_alpha() == 0.4
    assert by_label["Teso / Lake Kyoga (URCS)"].get_alpha() == 0.4
    assert by_label["Karamoja (out of season from November)"].get_alpha() == 1.0
    elgon = [ln for ln in lines if ln.get_color() == notify.ZONE_COLOR["elgon"]]
    full = [ln for ln in elgon if ln.get_alpha() is None]
    assert [list(ln.get_ydata()) for ln in full] == [[150.0]]


def history_days(*days: str, met_on: str | None = None) -> pd.DataFrame:
    """Backfilled days: Karamoja at 80 % of its threshold (met on `met_on`), others not met."""
    parts = []
    for d in days:
        h = day_table(
            {
                "teso_kyoga": [False],
                "elgon": [False],
                "karamoja": [d == met_on],
                "adjumani": [False],
            }
        )
        h["issue_date"] = pd.Timestamp(d)
        h.loc[h.zone.eq("karamoja"), "value"] = 1.6
        parts.append(h)
    return pd.concat(parts, ignore_index=True)


def test_chart_draws_backfilled_days_like_the_record(monkeypatch, tmp_path):
    day = day_table(
        {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    )
    figs = []
    monkeypatch.setattr(notify.plt, "close", figs.append)
    notify.chart(day, tmp_path / "a.png")
    notify.chart(day, tmp_path / "b.png", history_days("2026-11-17", "2026-11-18"))
    plain, both = (f.axes[0] for f in figs)
    k = next(ln for ln in both.get_lines() if ln.get_label().startswith("Karamoja"))
    assert list(k.get_ydata()) == [80.0, 80.0, 50.0]  # the two backfilled days, then the record
    legend = [[t.get_text() for t in a.get_legend().get_texts()] for a in (plain, both)]
    assert legend[0] == legend[1] and len(both.patches) == 0  # no extra entry, no shading


def test_chart_breaks_the_line_on_a_day_with_no_reading(monkeypatch, tmp_path):
    day = day_table(
        {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    )  # 19 Nov
    figs = []
    monkeypatch.setattr(notify.plt, "close", figs.append)
    notify.chart(day, tmp_path / "c.png", history_days("2026-11-17"))
    k = next(ln for ln in figs[0].axes[0].get_lines() if ln.get_label().startswith("Karamoja"))
    y = list(k.get_ydata())
    assert y[0] == 80.0 and np.isnan(y[1]) and y[2] == 50.0  # 18 Nov is missing, not bridged
    (band,) = figs[0].axes[0].patches  # the day with no run is marked as data missing
    start = notify.mdates.num2date(band.get_x()).replace(tzinfo=None)
    assert pd.Timestamp(start) == pd.Timestamp("2026-11-17 12:00")


def test_backfilled_days_count_in_the_season_table_not_the_headline(monkeypatch):
    day = day_table(
        {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    )
    history = history_days("2026-11-17", "2026-11-18", met_on="2026-11-17")
    subject, body = notify.render(day, day, "chart.png", history=history)
    plain_subject, without = notify.render(day, day, "chart.png")
    assert "daily runs since" not in body and "daily run since" not in body  # no run count
    assert "alculated later" not in body and "archived" not in body  # no provenance text
    assert subject == plain_subject  # a met backfilled day is not today's headline
    assert "first met 17 Nov" in body and "first met" not in without


def test_backfilled_keeps_only_the_days_the_record_lacks(monkeypatch):
    season = day_table(
        {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    )  # 19 Nov
    stored = history_days("2026-11-17", "2026-11-19", "2026-11-20")
    read = []
    monkeypatch.setattr(R, "blob_exists", lambda blob: True)
    monkeypatch.setattr(
        R.stratus, "load_parquet_from_blob", lambda blob, stage: read.append(blob) or stored
    )
    out = R.backfilled(season)
    assert sorted(out.issue_date.unique()) == [pd.Timestamp("2026-11-17")]
    assert read == [f"{R.BACKFILL}/season/2026.parquet"]
    monkeypatch.setattr(R, "blob_exists", lambda blob: False)
    assert R.backfilled(season) is None


def test_backfill_refuses_a_day_the_job_ran(monkeypatch):
    from monitoring import backfill

    full = day_table(
        {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    )
    monkeypatch.setattr(R, "blob_exists", lambda blob: "/daily/2026-11-19" in blob)
    monkeypatch.setattr(R.stratus, "load_parquet_from_blob", lambda blob, stage: full)
    monkeypatch.setattr(R, "Inputs", lambda: pytest.fail("evaluated a day the job ran"))
    with pytest.raises(SystemExit, match="the daily job ran"):
        backfill.main("2026-11-19")
    with pytest.raises(SystemExit, match="outside"):
        backfill.main("2026-09-30")


def test_send_puts_the_backfilled_days_on_the_chart(monkeypatch, fake_listmonk):
    monkeypatch.delenv("DRY_RUN", raising=False)
    day = day_table(
        {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    )
    history = history_days("2026-11-17", met_on="2026-11-17")
    seen = []
    real = notify.chart
    monkeypatch.setattr(notify, "chart", lambda s, p, h=None: seen.append(h) or real(s, p, h))
    out = notify.send(day, day, history=history)
    assert seen[0] is history and "first met 17 Nov" in Path(out["html"]).read_text()
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("TEST_EMAIL", "true")
    monkeypatch.delenv("LISTMONK_LIST_ID", raising=False)
    notify.send(day, day, history=history)  # the path the job takes
    assert seen[1] is history and "first met 17 Nov" in fake_listmonk.last_body


@pytest.fixture
def daily_run(monkeypatch):
    """daily.main on a past issue in dry-run mode: nothing waits, nothing is written or sent."""
    day = day_table(
        {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    )
    sent = {}
    monkeypatch.setenv("MONITORING_DATE", "2026-11-19")
    monkeypatch.delenv("DRY_RUN", raising=False)
    monkeypatch.setattr(R, "Inputs", lambda: None)
    monkeypatch.setattr(R, "evaluate_issue", lambda issue, inp, live, **kw: day)
    monkeypatch.setattr(R, "blob_exists", lambda blob: False)
    monkeypatch.setattr(R, "glofas_version_status", lambda issue=None: "checked")
    monkeypatch.setattr(R, "glofas_v4_gone", lambda issue=None: False)
    monkeypatch.setattr(R, "evaluate_v5", lambda issue, inp: None)
    monkeypatch.setattr(
        notify, "send", lambda d, s, **kw: sent.update(kw, season=s) or {"sent": False}
    )
    return sent


def test_daily_passes_the_backfilled_days_to_the_email(monkeypatch, daily_run):
    # the whole season's later readings for the season table, the last two weeks for the chart
    old, recent_day = history_days("2026-11-01"), history_days("2026-11-17")
    every = pd.concat([old, recent_day], ignore_index=True)
    asked = []
    monkeypatch.setattr(R, "backfilled", lambda season, days=None: asked.append(days) or every)
    daily.main()
    # the chart and the table both cover the whole season
    assert asked == [None] and daily_run["later"] is every and daily_run["history"] is every
    assert list(daily_run["season"].issue_date.unique()) == [ISSUE]  # the record only


def test_daily_rerun_of_a_past_day_ignores_the_days_after_it(monkeypatch, daily_run):
    met = {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    after = day_table(met).assign(issue_date=ISSUE + pd.Timedelta(days=2))  # 21 Nov
    before = day_table(met).assign(issue_date=ISSUE - pd.Timedelta(days=1))  # 18 Nov
    old = pd.concat([before, after], ignore_index=True)
    monkeypatch.setattr(R, "blob_exists", lambda blob: blob.endswith("season/2026.parquet"))
    monkeypatch.setattr(daily.stratus, "load_parquet_from_blob", lambda blob, stage: old)
    monkeypatch.setattr(R, "backfilled", lambda season, days=None: None)
    daily.main()
    days = sorted(daily_run["season"].issue_date.unique())
    assert days == [ISSUE - pd.Timedelta(days=1), ISSUE]


def test_chart_starts_on_the_first_reading_and_bands_a_day_without_one(tmp_path, monkeypatch):
    monkeypatch.setattr(notify, "SEASON_START", (10, 1))
    met = {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    days = [day_table(met).assign(issue_date=pd.Timestamp(f"2026-10-{d:02d}")) for d in (4, 6)]
    figs = []
    monkeypatch.setattr(notify.plt, "close", figs.append)
    notify.chart(pd.concat(days, ignore_index=True), tmp_path / "c.png")
    ax = figs[0].axes[0]
    assert len(ax.patches) == 1  # 5 Oct, between two readings
    lo = notify.mdates.num2date(ax.get_xlim()[0]).replace(tzinfo=None)
    assert pd.Timestamp(lo) == pd.Timestamp("2026-10-03")  # one day of margin before 4 Oct


def test_daily_sends_without_the_backfill_when_it_cannot_be_read(monkeypatch, daily_run):
    def broken(season, days=None):
        raise OSError("blob down")

    monkeypatch.setattr(R, "backfilled", broken)
    daily.main()
    assert daily_run["history"] is None and daily_run["later"] is None


@pytest.fixture
def backfill_run(monkeypatch):
    """backfill.main with no blob and no feeds: returns the blob names it writes."""
    written = []
    monkeypatch.setattr(R, "blob_exists", lambda blob: False)
    monkeypatch.setattr(R, "Inputs", lambda: None)
    monkeypatch.setattr(
        R.stratus, "upload_parquet_to_blob", lambda df, blob, stage=None: written.append(blob)
    )
    return written


def test_backfill_writes_only_under_the_backfill_prefix(monkeypatch, backfill_run):
    from monitoring import backfill

    day = day_table(
        {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    )
    monkeypatch.setattr(
        R, "evaluate_issue", lambda issue, inp, live: pytest.fail("live") if live else day
    )
    backfill.main("2026-11-19")
    assert backfill_run and all(b.startswith(R.BACKFILL + "/") for b in backfill_run)
    assert {b.removeprefix(R.BACKFILL) for b in backfill_run} == {
        "/daily/2026-11-19.parquet",
        "/season/2026.parquet",
    }


def test_backfill_refuses_a_future_day_and_stores_no_day_with_gaps(monkeypatch, backfill_run):
    from monitoring import backfill

    gaps = day_table(
        {"teso_kyoga": [None], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    )
    gaps["detail"] = ""  # the guard reads the result, not the text
    monkeypatch.setattr(R, "evaluate_issue", lambda issue, inp, live: gaps)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 19, 12, tzinfo=UTC)

    monkeypatch.setattr(backfill, "datetime", Clock)
    for day in ("2026-11-19", "2026-11-20"):  # today: the daily job's day; and later
        with pytest.raises(SystemExit, match="not over"):
            backfill.main(day)
    with pytest.raises(SystemExit, match="not fully evaluated"):
        backfill.main("2026-11-18")
    assert backfill_run == []


def test_backfilled_days_in_words():
    days = pd.Series(pd.to_datetime(["2026-11-01", "2026-11-02", "2026-11-23", "2026-12-05"]))
    assert notify._days_text(days) == "1 to 2 November, 23 November and 5 December"
    days = pd.Series(pd.to_datetime(["2026-10-30", "2026-10-31", "2026-11-01"]))
    assert notify._days_text(days) == "30 October to 1 November"
    assert notify._days_text(pd.Series(pd.to_datetime(["2026-11-17"]))) == "17 November"
    days = pd.Series(pd.to_datetime(["2026-11-03", "2026-11-01", "2026-11-02", "2026-11-01"]))
    assert notify._days_text(days) == "1 to 3 November"  # unsorted, repeated rows


def test_a_season_cell_is_yellow_only_for_gaps_in_the_last_two_weeks():
    met = {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    # every day from 5 to 19 Nov read; Adjumani not evaluated on one of them
    days = [day_table(met).assign(issue_date=ISSUE - pd.Timedelta(days=k)) for k in range(15)]

    def with_gap(k):
        d = [x.astype({"met": object}) for x in days]
        d[k].loc[d[k].zone.eq("adjumani"), "met"] = None
        return pd.concat(d, ignore_index=True)

    def adjumani(season):
        t = notify.season_table(season).set_index("zone").loc["adjumani"]
        html = notify.season_html(season)
        row = html[html.index(notify.ZONE_LABEL["adjumani"]) :].split("</tr>")[0]
        return t.days_with_gaps, t.recent_gaps, notify._GAP in row, "readings missing" in row

    old = with_gap(notify.RECENT_DAYS)  # 5 Nov: 15 days ago
    assert adjumani(old) == (1, 0, False, False)  # counted, not yellow
    row = notify.season_html(old)
    assert row[row.index(notify.ZONE_LABEL["adjumani"]) :].split("</tr>")[0].endswith(">0</td>")
    edge = with_gap(notify.RECENT_DAYS - 1)  # 6 Nov: in
    assert adjumani(edge) == (1, 1, True, True)
    assert "readings missing for 6 November</span>" in notify.season_html(edge)


def test_season_table_counts_readings_calculated_later_for_a_day_the_job_ran():
    met = {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    today = day_table(met)  # 19 Nov
    gap = day_table(met | {"adjumani": [None]})
    gap["issue_date"] = ISSUE - pd.Timedelta(days=1)  # 18 Nov: no reading on the day
    season = pd.concat([gap, today], ignore_index=True)
    later = gap[gap.zone == "adjumani"].assign(met=True)  # calculated later: met

    def row(html):
        return html[html.index(notify.ZONE_LABEL["adjumani"]) :].split("</tr>")[0]

    assert notify._GAP in row(notify.season_html(season))  # the record alone: yellow
    filled = notify.with_later(season, later)
    html = row(notify.season_html(filled))
    assert "first met 18 Nov" in html and html.endswith(">1</td>")  # counted as met
    assert len(filled) == len(season) and filled.met.notna().all()
    assert season.met.isna().sum() == 1  # the record itself is unchanged
    # a day the job did not run is added to the season table as it is
    other = later.assign(issue_date=ISSUE - pd.Timedelta(days=3))
    both = notify.with_later(season, other)
    assert len(both) == len(season) + len(other)
    assert both.issue_date.eq(ISSUE - pd.Timedelta(days=3)).sum() == len(other)
    # only the triggers calculated later are replaced: a second trigger still missing stays
    two = day_table(met | {"adjumani": [None, None]})
    two["issue_date"] = ISSUE - pd.Timedelta(days=1)
    two.loc[two.index[-1], "trigger"] = "lake"
    season2 = pd.concat([two, today], ignore_index=True)
    part = two[(two.zone == "adjumani") & (two.trigger != "lake")].assign(met=False)
    html = row(notify.season_html(notify.with_later(season2, part)))
    assert notify._GAP in html and "readings missing for 18 November" in html


def test_later_readings_never_replace_a_place_the_job_evaluated_on_the_day(tmp_path, monkeypatch):
    met = {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    today = day_table(met)  # 19 Nov
    day18 = day_table(met | {"elgon": [True, None]})  # one trigger: met at P1, P2 missing
    day18["issue_date"] = ISSUE - pd.Timedelta(days=1)
    elgon = day18.zone.eq("elgon")
    day18.loc[elgon, "place"] = ["P1", "P2"]
    season = pd.concat([day18, today], ignore_index=True)
    # the fill re-reads the trigger at every place, with a different input: P1 not met there
    later = day18[elgon].assign(met=False)
    filled = notify.with_later(season, later)
    e = filled[filled.zone.eq("elgon") & filled.issue_date.eq(day18.issue_date.iloc[0])]
    assert dict(zip(e.place, e.met, strict=True)) == {"P1": True, "P2": False}
    row = notify.season_html(filled)
    row = row[row.index(notify.ZONE_LABEL["elgon"]) :].split("</tr>")[0]
    assert "first provisionally met 18 Nov" in row and row.endswith(">1</td>")
    # the chart reads the same rows: one reading per place, the job's own at P1
    seen = []
    monkeypatch.setattr(notify, "closeness", lambda df: seen.append(df) or df.value * 0)
    monkeypatch.setattr(notify.plt, "close", lambda fig: None)
    notify.chart(season, tmp_path / "c.png", later)
    rows = seen[0][seen[0].zone.eq("elgon") & seen[0].issue_date.eq(day18.issue_date.iloc[0])]
    assert sorted(rows.place) == ["P1", "P2"] and rows.set_index("place").met["P1"]


def test_teso_detail_at_zero_share_names_only_the_highest_median():
    q = forecast({})  # no member over anywhere
    q[:, 5, 0, 0] = 4.0  # district B: median 0.4x at the 144 h step only
    b = ev.teso(q, UNITS, ISSUE).set_index("place").loc["B", "detail"]
    assert b == "District B district, 24 Nov: median forecast 40% of the 1-in-5-year flow"


def test_season_table_keeps_an_old_day_met_later_after_it_leaves_the_chart():
    met = {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    today = day_table(met)  # 19 Nov
    gap = day_table(met | {"adjumani": [None]})
    gap["issue_date"] = ISSUE - pd.Timedelta(days=20)  # 30 Oct: outside the chart's two weeks
    season = pd.concat([gap, today], ignore_index=True)
    later = gap[gap.zone == "adjumani"].assign(met=True)
    _, body = notify.render(today, season, "chart.png", history=later.iloc[:0], later=later)
    row = body[body.index(notify.ZONE_LABEL["adjumani"]) :].split("</tr>")[0]
    assert "first met 30 Oct" in row and row.endswith(">1</td>")


def test_karamoja_is_labelled_out_of_season_in_november_and_december_only():
    met = {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    nov = day_table(met)  # 19 Nov
    oct_ = nov.assign(issue_date=pd.Timestamp("2026-10-19"))
    for day, labelled in ((nov, True), (oct_, False)):
        _, body = notify.render(day, day, "chart.png")
        season, today = body.split("Today's results")
        for html in (season, today):
            row = html[html.index(">Karamoja") :].split("</td>")[0]
            assert ("out of season" in row) == labelled
            assert "out of season" not in html.replace(row, "")  # no other zone
    assert notify.out_of_season("karamoja", 12) and not notify.out_of_season("adjumani", 12)


def test_a_recent_day_with_no_reading_at_all_shows_as_missing(monkeypatch):
    monkeypatch.setattr(notify, "SEASON_START", (10, 1))
    met = {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    days = [day_table(met).assign(issue_date=ISSUE - pd.Timedelta(days=k)) for k in range(14)]
    season = pd.concat(days, ignore_index=True)
    assert "readings missing" not in notify.season_html(season)  # all 14 days read
    season = season[season.issue_date != ISSUE - pd.Timedelta(days=3)]  # 16 Nov: no rows
    html = notify.season_html(season)
    assert html.count("readings missing for 16 November<") == 4  # every zone
    # days before the first reading are not the season's: not named
    season = pd.concat(days[:13], ignore_index=True)  # from 7 Nov
    assert "readings missing" not in notify.season_html(season)


def test_season_heading_starts_at_the_first_reading_on_or_after_the_season_start(monkeypatch):
    monkeypatch.setattr(notify, "SEASON_START", (10, 1))
    met = {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    day = day_table(met)  # 19 Nov; e.g. the backfill store could not be read
    _, body = notify.render(day, day, "chart.png")
    assert "Season so far: 19 November to 19 November</h3>" in body
    early = day.assign(issue_date=pd.Timestamp("2026-09-28"))  # before the season: left out
    oct3 = day.assign(issue_date=pd.Timestamp("2026-10-03"))
    _, body = notify.render(day, pd.concat([early, oct3, day]), "chart.png")
    assert "Season so far: 3 October to 19 November</h3>" in body


def test_the_2026_season_counts_from_16_november(monkeypatch, tmp_path):
    monkeypatch.setattr(notify, "SEASON_START_BY_YEAR", {2026: (11, 16)})
    assert notify.season_start(pd.Timestamp("2026-12-01")) == pd.Timestamp("2026-11-16")
    assert notify.season_start(pd.Timestamp("2027-12-01")) == pd.Timestamp(
        2027, *notify.SEASON_START
    )
    # a re-run of a day before the start: the season starts on that day, the email still renders
    assert notify.season_start(pd.Timestamp("2026-11-10")) == pd.Timestamp("2026-11-10")
    met10 = {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    d10 = day_table(met10).assign(issue_date=pd.Timestamp("2026-11-10"))
    assert "Season so far: 10 November to 10 November</h3>" in notify.render(d10, d10, "c.png")[1]
    met = {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    day = day_table(met)  # 19 Nov
    early = day_table(met | {"elgon": [True]}).assign(issue_date=pd.Timestamp("2026-10-26"))
    later_days = [day.assign(issue_date=pd.Timestamp(f"2026-11-{d}")) for d in (16, 17, 18)]
    history = pd.concat([early, *later_days], ignore_index=True)
    _, body = notify.render(day, day, "chart.png", history=history)
    assert "Season so far: 16 November to 19 November</h3>" in body
    assert "first provisionally met" not in body  # 26 Oct is before the season's start
    figs = []
    monkeypatch.setattr(notify.plt, "close", figs.append)
    notify.chart(day, tmp_path / "c.png", history)
    lo = notify.mdates.num2date(figs[0].axes[0].get_xlim()[0]).replace(tzinfo=None)
    assert pd.Timestamp(lo) == pd.Timestamp("2026-11-15")  # one day of margin before 16 Nov


def test_email_has_no_first_person_and_a_sized_chart():
    met = {"teso_kyoga": [False], "elgon": [True], "karamoja": [None], "adjumani": [False]}
    day = day_table(met)
    subject, body = notify.render(day, day, "chart.png", "GloFAS v4 is still operational")
    text = re.sub(r"<[^>]+>", " ", subject + body)
    assert not re.search(r"(?i)\b(our|we|us)\b", text)
    assert "<img src='chart.png' width='760'" in body  # Outlook sizes images by the attribute


def test_page_reads_the_teso_median_from_old_and_new_detail_lines():
    d = pd.Series(
        [
            "highest member median 0.32 x the 5-year level: X (admin 4), step 1 d",
            "highest median forecast 32% of the 1-in-5-year flow: X sub-county, 1 Dec",
        ]
    )
    old = d.str.extract(r"median ([\d.]+) x")[0].astype(float)
    new = d.str.extract(r"median forecast ([\d.]+)%")[0].astype(float) / 100
    assert old.fillna(new).tolist() == pytest.approx([0.32, 0.32])


def test_backfilled_keeps_only_the_last_two_weeks(monkeypatch):
    season = day_table(
        {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    )  # 19 Nov
    stored = history_days("2026-11-05", "2026-11-06", "2026-11-18")
    monkeypatch.setattr(R, "blob_exists", lambda blob: True)
    monkeypatch.setattr(R.stratus, "load_parquet_from_blob", lambda blob, stage: stored)
    out = R.backfilled(season, days=14)
    assert sorted(out.issue_date.unique()) == [
        pd.Timestamp("2026-11-06"),
        pd.Timestamp("2026-11-18"),
    ]


def test_chart_marks_days_with_missing_data_lightly(monkeypatch, tmp_path):
    met = {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    day = day_table(met)
    gap = day_table(met | {"teso_kyoga": [None]})
    gap["issue_date"] = ISSUE - pd.Timedelta(days=1)
    figs = []
    monkeypatch.setattr(notify.plt, "close", figs.append)
    notify.chart(day, tmp_path / "a.png")
    notify.chart(pd.concat([gap, day]), tmp_path / "b.png")
    clean, marked = (f.axes[0] for f in figs)
    assert len(clean.patches) == 0 and "data missing" not in [
        t.get_text() for t in clean.get_legend().get_texts()
    ]
    assert len(marked.patches) == 1  # one band, centred on 18 Nov
    start = notify.mdates.num2date(marked.patches[0].get_x()).replace(tzinfo=None)
    assert pd.Timestamp(start) == pd.Timestamp("2026-11-17 12:00")
    assert marked.get_legend().get_texts()[-1].get_text() == "data missing"


def test_chart_spans_the_days_plotted_not_the_whole_window(monkeypatch, tmp_path):
    day = day_table(
        {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    )  # 19 Nov
    figs = []
    monkeypatch.setattr(notify.plt, "close", figs.append)
    notify.chart(day, tmp_path / "c.png", history_days("2026-11-10"))
    lo, hi = (
        pd.Timestamp(d.replace(tzinfo=None))
        for d in notify.mdates.num2date(figs[0].axes[0].get_xlim())
    )
    assert (lo, hi) == (pd.Timestamp("2026-11-09"), pd.Timestamp("2026-11-20"))


# --- filling the triggers a run could not evaluate (backfill.fill_gaps, fill_recent_gaps) -------

FILL_BY = datetime(2026, 11, 20, 16, 20, tzinfo=UTC)
GAPS = {("teso_kyoga", "teso_kyoga trigger"), ("elgon", "elgon T2")}


def _inp():
    from types import SimpleNamespace

    return SimpleNamespace(cfg={"t2": {"short": "elgon T2"}})


INP = _inp()  # part_of reads the Elgon T2 label from the config


def gap_day(day: str = "2026-11-19") -> pd.DataFrame:
    """A day the job ran: Teso and Elgon T2 not evaluated; Elgon T3 and the rest evaluated."""
    d = day_table(
        {"teso_kyoga": [None], "elgon": [None, False], "karamoja": [False], "adjumani": [False]}
    )
    d.loc[d.zone.eq("elgon"), "trigger"] = ["elgon T2", "elgon T3"]
    d["issue_date"] = pd.Timestamp(day)
    return d


def evaluated(record: pd.DataFrame, value: float = 1.6) -> pd.DataFrame:
    """The same day worked out later: every trigger not met, every reading at `value`."""
    out = record.copy()
    out["value"], out["detail"], out["source"] = value, "", "later"
    out["met"] = pd.Series(False, index=out.index, dtype=object)  # as ev.frame: may hold None
    return out


def only_gaps(rows: pd.DataFrame) -> pd.DataFrame:
    return rows[[k in GAPS for k in zip(rows.zone, rows.trigger, strict=True)]]


@pytest.fixture
def blob(monkeypatch):
    """An in-memory dev blob for run.py and backfill.py: {blob name: DataFrame}."""
    store = {}
    monkeypatch.setattr(R, "blob_exists", lambda b: b in store)
    monkeypatch.setattr(R.stratus, "load_parquet_from_blob", lambda b, stage: store[b].copy())
    monkeypatch.setattr(
        R.stratus,
        "upload_parquet_to_blob",
        lambda df, b, stage=None: store.update({b: df.copy()}),
    )
    monkeypatch.setattr(R, "_NUDGE", {})
    return store


def test_fill_stores_only_the_triggers_the_record_lacks(monkeypatch, blob):
    from monitoring import backfill

    rec, asked = gap_day(), []

    def later(issue, inp, live, gl_deadline=None, need=None):
        asked.append((live, gl_deadline, need))
        return evaluated(rec)

    monkeypatch.setattr(R, "evaluate_issue", later)
    R._NUDGE[ISSUE.date()] = 5  # a re-run in this process has asked for areas 0-4
    out = backfill.fill_gaps(ISSUE.date(), INP, rec, deadline=FILL_BY)
    assert set(zip(out.zone, out.trigger, strict=True)) == GAPS and out.met.eq(False).all()
    assert asked == [(False, FILL_BY, {"glofas"})]  # archived, own deadline, GloFAS only
    assert set(blob) == {
        f"{R.BACKFILL}/daily/2026-11-19.parquet",
        f"{R.BACKFILL}/season/2026.parquet",
    }  # never the record
    assert 30 <= R._NUDGE[ISSUE.date()] < 50  # an area the day's own retries did not ask for


def test_fill_leaves_out_a_trigger_still_missing_a_place(monkeypatch, blob):
    from monitoring import backfill

    rec = gap_day()
    later = evaluated(rec)
    later.loc[later.zone.eq("teso_kyoga"), "met"] = None
    monkeypatch.setattr(R, "evaluate_issue", lambda issue, inp, live, **kw: later)
    out = backfill.fill_gaps(ISSUE.date(), INP, rec)
    assert set(zip(out.zone, out.trigger, strict=True)) == {("elgon", "elgon T2")}
    later.loc[later.zone.eq("elgon"), "met"] = None
    blob.clear()
    assert backfill.fill_gaps(ISSUE.date(), INP, rec) is None and blob == {}
    monkeypatch.setattr(R, "evaluate_issue", lambda *a, **k: pytest.fail("nothing to fill"))
    assert backfill.fill_gaps(ISSUE.date(), INP, rec, filled=GAPS) is None
    assert backfill.fill_gaps(ISSUE.date(), INP, rec, skip={"glofas"}) is None


def test_a_trigger_filled_again_replaces_its_own_rows_only(blob):
    from monitoring import backfill

    rec = evaluated(gap_day())
    teso, t2 = rec[rec.zone.eq("teso_kyoga")], rec[rec.trigger.eq("elgon T2")]
    backfill.store(teso)
    backfill.store(t2)
    backfill.store(evaluated(teso, value=1.9))
    for name in ("daily/2026-11-19", "season/2026"):
        held = blob[f"{R.BACKFILL}/{name}.parquet"]
        assert sorted(zip(held.trigger, held.value, strict=True)) == [
            ("elgon T2", 1.6),
            ("teso_kyoga trigger", 1.9),
        ]


def test_backfilled_returns_fills_only_where_the_record_has_a_gap(blob):
    full = day_table(
        {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    )
    full["issue_date"] = pd.Timestamp("2026-11-18")
    season = pd.concat([full, gap_day()], ignore_index=True)  # 18 Nov full, 19 Nov with gaps
    blob[f"{R.BACKFILL}/season/2026.parquet"] = pd.concat(
        [history_days("2026-11-17"), evaluated(gap_day()), evaluated(full)], ignore_index=True
    )
    out = R.backfilled(season)
    got = set(zip(out.issue_date.dt.strftime("%d"), out.zone, out.trigger, strict=True))
    assert {k[1:] for k in got if k[0] == "19"} == GAPS  # not the readings the job made
    assert {k[1] for k in got if k[0] == "17"} == set(notify.zones())  # the day not run, whole
    assert not any(k[0] == "18" for k in got)  # a day the job evaluated in full


def test_chart_draws_a_filled_trigger_in_place_of_its_gap(monkeypatch, tmp_path):
    season = gap_day()
    figs = []
    monkeypatch.setattr(notify.plt, "close", figs.append)
    notify.chart(season, tmp_path / "a.png")
    notify.chart(season, tmp_path / "b.png", only_gaps(evaluated(season)))
    gap, filled = (f.axes[0] for f in figs)

    def teso(ax):
        return next(ln for ln in ax.get_lines() if ln.get_label().startswith("Teso"))

    assert np.isnan(teso(gap).get_ydata()[0]) and teso(filled).get_ydata()[0] == 80.0
    assert len(gap.patches) == 1 and len(filled.patches) == 0  # no "data missing" band once filled


def test_email_covers_the_season_without_naming_readings_calculated_later(monkeypatch):
    monkeypatch.setattr(notify, "SEASON_START", (10, 1))
    today = day_table(
        {"teso_kyoga": [False], "elgon": [False], "karamoja": [False], "adjumani": [False]}
    )  # 19 Nov
    season = pd.concat([gap_day("2026-11-18"), today], ignore_index=True)
    fills = only_gaps(evaluated(gap_day("2026-11-18")))
    history = pd.concat([history_days("2026-11-16"), fills], ignore_index=True)
    _, body = notify.render(today, season, "chart.png", history=history)
    # the first reading is 16 November (a day not run): the season starts there, not 1 October
    assert "Season so far: 16 November to 19 November</h3>" in body
    assert "alculated later" not in body and "daily run" not in body
    caption = body.split("<img")[1].split("Today's results")[0]
    assert "Paler lines: zones shown for information." in caption
    assert "the chart shows the rain." in caption
    # the season table counts every reading calculated later, days not run included
    table = notify.season_html(notify.with_later(season, history))
    assert table in body and table != notify.season_html(season)


def test_gaps_of_the_whole_season_newest_first_skipping_today_and_filled_days(monkeypatch, blob):
    from monitoring import backfill

    days = ["2026-11-06", "2026-11-10", "2026-11-17", "2026-11-18", "2026-11-19"]
    season = pd.concat([gap_day(d) for d in days], ignore_index=True)
    blob[f"{R.BACKFILL}/season/2026.parquet"] = only_gaps(evaluated(gap_day("2026-11-18")))
    asked = []

    def later(issue, inp, live, gl_deadline=None, need=None):
        asked.append((issue, gl_deadline))
        return evaluated(gap_day(f"{issue:%Y-%m-%d}"))

    monkeypatch.setattr(R, "evaluate_issue", later)
    t0 = datetime.now(UTC)
    filled = backfill.fill_recent_gaps(season, INP, today=ISSUE.date())
    want = [date(2026, 11, 17), date(2026, 11, 10), date(2026, 11, 6)]  # 6 Nov: 13 days back
    assert [a for a, _ in asked] == want == filled  # 19 Nov is today; 18 Nov already filled
    assert all(t0 < dl <= datetime.now(UTC) + backfill.FILL_WAIT for _, dl in asked)


def test_the_fill_before_the_email_starts_no_day_past_its_cap(monkeypatch, blob):
    from monitoring import backfill

    days = ["2026-11-17", "2026-11-18", "2026-11-19"]
    season = pd.concat([gap_day(d) for d in days], ignore_index=True)
    asked = []

    def later(issue, inp, live, gl_deadline=None, need=None):
        asked.append((issue, gl_deadline))
        return evaluated(gap_day(f"{issue:%Y-%m-%d}"))

    monkeypatch.setattr(R, "evaluate_issue", later)
    past = datetime.now(UTC) - timedelta(seconds=1)
    assert backfill.fill_recent_gaps(season, INP, today=ISSUE.date(), until=past) == []
    assert asked == []
    soon = datetime.now(UTC) + timedelta(minutes=5)  # under FILL_WAIT: GloFAS waits to the cap
    filled = backfill.fill_recent_gaps(season, INP, today=ISSUE.date(), until=soon)
    assert filled == [date(2026, 11, 18), date(2026, 11, 17)]
    assert all(dl == soon for _, dl in asked)  # gap_day's gaps are GloFAS: Teso, Elgon T2


def test_the_fill_stops_starting_days_once_its_cap_passes(monkeypatch, blob):
    from monitoring import backfill

    days = ["2026-11-16", "2026-11-17", "2026-11-18", "2026-11-19"]
    season = pd.concat([gap_day(d) for d in days], ignore_index=True)
    until = datetime.now(UTC) + timedelta(minutes=15)
    asked = []

    def later(issue, inp, live, gl_deadline=None, need=None):
        asked.append(issue)
        if issue == date(2026, 11, 17):  # this day's GloFAS request ran to the cap
            monkeypatch.setattr(backfill, "datetime", Late)
        return evaluated(gap_day(f"{issue:%Y-%m-%d}"))

    class Late(datetime):
        @classmethod
        def now(cls, tz=None):
            return until + timedelta(seconds=1)

    monkeypatch.setattr(R, "evaluate_issue", later)
    backfill.fill_recent_gaps(season, INP, today=ISSUE.date(), until=until)
    assert asked == [date(2026, 11, 18), date(2026, 11, 17)]  # 16 Nov left for after the email


def test_the_rain_of_every_day_is_filled_before_any_glofas(monkeypatch, blob):
    from monitoring import backfill

    def rain_gap(day):  # GloFAS and Karamoja's rain not evaluated
        d = gap_day(day)
        d.loc[d.zone.eq("karamoja"), "met"] = None
        return d

    season = pd.concat([rain_gap(d) for d in ("2026-11-17", "2026-11-18")], ignore_index=True)
    monkeypatch.setattr(R, "v4_archived_to", lambda: pytest.fail("EWDS dates read"))
    asked = []

    def later(issue, inp, live, gl_deadline=None, need=None):
        asked.append((issue, need))
        return evaluated(rain_gap(f"{issue:%Y-%m-%d}"))

    monkeypatch.setattr(R, "evaluate_issue", later)
    backfill.fill_recent_gaps(season, INP, today=ISSUE.date(), only={"chirps"})
    assert asked == [(date(2026, 11, 18), {"chirps"}), (date(2026, 11, 17), {"chirps"})]
    assert set(blob[f"{R.BACKFILL}/season/2026.parquet"].zone) == {"karamoja"}
    asked.clear()  # then the rest: the rain already held is not asked for again
    monkeypatch.setattr(R, "v4_archived_to", lambda: None)
    backfill.fill_recent_gaps(season, INP, today=ISSUE.date())
    assert asked and all("chirps" not in need for _, need in asked)


def test_recent_gaps_never_raise_and_stop_when_out_of_time(monkeypatch, blob):
    from monitoring import backfill

    season = pd.concat([gap_day("2026-11-17"), gap_day("2026-11-18")], ignore_index=True)

    def down(*a, **k):
        raise ConnectionError("EWDS down")

    monkeypatch.setattr(R, "evaluate_issue", down)
    assert backfill.fill_recent_gaps(season, INP, today=ISSUE.date()) == []
    monkeypatch.setattr(R, "_STARTED", datetime.now(UTC) - backfill.JOB_BUDGET)
    monkeypatch.setattr(R, "evaluate_issue", lambda *a, **k: pytest.fail("past the job budget"))
    assert backfill.fill_recent_gaps(season, INP, today=ISSUE.date()) == []


def test_backfill_cli_fills_a_day_the_job_ran_with_gaps(monkeypatch, blob):
    from monitoring import backfill

    rec = gap_day("2026-11-18")
    blob[f"{R.OUT}/daily/2026-11-18.parquet"] = rec
    monkeypatch.setattr(R, "Inputs", _inp)
    monkeypatch.setattr(R, "evaluate_issue", lambda issue, inp, live, **kw: evaluated(rec))
    backfill.main("2026-11-18")
    held = blob[f"{R.BACKFILL}/daily/2026-11-18.parquet"]
    assert set(zip(held.zone, held.trigger, strict=True)) == GAPS
    assert blob[f"{R.OUT}/daily/2026-11-18.parquet"].equals(rec)  # the record as the job wrote it


def test_daily_fills_earlier_gaps_before_the_email_never_in_a_dry_run(monkeypatch, daily_run):
    from monitoring import backfill

    class Clock(datetime):  # the scheduled run: the issue day is today; time stands still
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 19, 12, tzinfo=UTC)

    monkeypatch.setattr(daily, "datetime", Clock)
    order = []
    monkeypatch.setattr(R, "backfilled", lambda season, days=None: order.append("read") or None)

    def fill(season, inp, until=None, only=None):
        what = f"fill {sorted(only)}" if only else "fill"
        order.append(f"{what} to {until:%H:%M}" if until else what)

    monkeypatch.setattr(backfill, "fill_recent_gaps", fill)
    daily.main()  # dry run
    assert order == ["read"]
    monkeypatch.setattr(notify, "check_config", lambda: (False, True))
    monkeypatch.setattr(daily, "keep_fuller", lambda day, blob: day)
    monkeypatch.setattr(R, "write", lambda day: None)
    monkeypatch.setattr(R, "append", lambda new, blob: None)
    monkeypatch.setattr(notify, "send", lambda d, s, **kw: order.append("send") or {"sent": False})
    order.clear()
    daily.main()
    # filled before the email reads the season's later readings, capped at 15 min; within the
    # cap, nothing is asked for again after the email
    assert order == ["fill ['chirps'] to 12:15", "fill to 12:15", "read", "send"]
    monkeypatch.setenv("PRE_EMAIL_FILL_MINUTES", "0")  # the cap reached: the rest after the email
    order.clear()
    daily.main()
    assert order == ["fill ['chirps'] to 12:00", "fill to 12:00", "read", "send", "fill"]
    monkeypatch.delenv("PRE_EMAIL_FILL_MINUTES")
    monkeypatch.setenv("MONITORING_DATE", "2026-11-18")  # a re-run of a past day
    order.clear()
    daily.main()
    assert order == ["read", "send"]

    def broken(season, inp, until=None, only=None):
        order.append("broken")
        raise OSError("blob down")

    monkeypatch.setattr(backfill, "fill_recent_gaps", broken)
    monkeypatch.setenv("MONITORING_DATE", "2026-11-19")
    order.clear()
    daily.main()  # a failed fill is a warning: the email still goes, and the fill is tried after
    assert order == ["broken", "read", "send", "broken"]


def test_a_bad_fill_cap_fails_the_run_before_any_wait(monkeypatch, daily_run):
    monkeypatch.setenv("PRE_EMAIL_FILL_MINUTES", "soon")
    monkeypatch.setattr(R, "evaluate_issue", lambda *a, **k: pytest.fail("evaluated"))
    with pytest.raises(ValueError):
        daily.main()


def test_glofas_issue_keeps_to_a_given_deadline(monkeypatch):
    monkeypatch.setattr(R, "_cached", lambda issue: None)
    monkeypatch.delenv("GLOFAS_OFFLINE", raising=False)
    monkeypatch.setattr(R, "glofas_v4_gone", lambda issue=None: False)
    old = (datetime.now(UTC) - timedelta(days=3)).date()
    monkeypatch.setattr(
        feeds, "download_glofas", lambda *a, **k: pytest.fail("submitted after the deadline")
    )
    with pytest.raises(TimeoutError):
        R.glofas_issue(old, deadline=datetime.now(UTC) - timedelta(minutes=1))
    seen = []

    def submit(issue, path, nudge, deadline):
        seen.append(deadline)
        raise ConnectionError("not published")

    monkeypatch.setattr(feeds, "download_glofas", submit)
    monkeypatch.setattr(R, "_STARTED", datetime.now(UTC) - timedelta(hours=4))  # day's wait over
    by = datetime.now(UTC) + timedelta(minutes=20)
    assert R.glofas_issue(old, deadline=by) is None and seen == [by]


def test_fill_reads_only_the_sources_of_the_missing_triggers(monkeypatch, blob, quiet_feeds):
    from monitoring import backfill

    rec = gap_day()
    rec["met"] = rec.met.astype(object)
    rec.loc[rec.zone.isin(["teso_kyoga", "elgon"]), "met"] = False
    rec.loc[rec.zone.eq("karamoja"), "met"] = None  # only the CHIRPS3-GEFS rain is missing
    monkeypatch.setattr(R, "glofas_issue", lambda *a, **k: pytest.fail("GloFAS requested"))
    monkeypatch.setattr(feeds, "gefs_c00_72h", lambda *a: pytest.fail("GEFS requested"))
    monkeypatch.setattr(feeds, "cpc_soil", lambda *a: pytest.fail("CPC requested"))
    out = R.evaluate_issue(ISSUE.date(), fake_inputs(), live=False, need={"chirps"})
    assert "karamoja" in set(out.zone) <= {"karamoja", "adjumani"}  # no GloFAS or T3 rows
    assert not out.trigger.eq("Lake Kyoga 180-day rise").any()  # and no lake
    asked = []
    monkeypatch.setattr(
        R, "evaluate_issue", lambda issue, inp, live, **kw: asked.append(kw["need"]) or out
    )
    backfill.fill_gaps(ISSUE.date(), INP, rec)
    assert asked == [{"chirps"}]
    assert R.part_of("adjumani", "Lake Kyoga 180-day rise", INP) == "lake"
    assert R.part_of("elgon", "elgon T3", INP) == "t3"


def test_a_stalled_glofas_fill_stops_glofas_for_the_rest_of_the_run(monkeypatch, blob):
    from monitoring import backfill

    rain_gap = gap_day("2026-11-16")
    rain_gap["met"] = rain_gap.met.astype(object)
    rain_gap.loc[rain_gap.zone.isin(["teso_kyoga", "elgon"]), "met"] = False
    rain_gap.loc[rain_gap.zone.eq("karamoja"), "met"] = None
    season = pd.concat([rain_gap, gap_day("2026-11-17"), gap_day("2026-11-18")])
    asked = []

    def stalled(issue, inp, live, gl_deadline=None, need=None):
        asked.append((issue.day, need))
        out = evaluated(gap_day(f"{issue:%Y-%m-%d}"))
        if "glofas" in need:
            out.loc[out.zone.isin(["teso_kyoga", "elgon"]), "met"] = None  # EWDS never delivered
        return out

    monkeypatch.setattr(R, "evaluate_issue", stalled)
    monkeypatch.setattr(backfill, "FILL_WAIT", timedelta(0))  # every try uses its whole wait
    backfill.fill_recent_gaps(season, INP, today=ISSUE.date())
    assert asked == [(18, {"glofas"}), (16, {"chirps"})]  # 17 Nov: no second GloFAS request


def test_no_glofas_fill_for_an_issue_the_form_does_not_list_as_v4(monkeypatch, blob):
    from monitoring import backfill

    # GloFAS gaps only (Teso and Elgon T2) on 16-18 Nov; the form lists v4.0 to 16 Nov
    def glofas_gap(d):
        g = gap_day(d)
        g["met"] = g.met.astype(object)
        g.loc[~g.zone.isin(["teso_kyoga", "elgon"]), "met"] = False
        return g

    season = pd.concat([glofas_gap(d) for d in ("2026-11-16", "2026-11-17", "2026-11-18")])
    asked = []

    def later(issue, inp, live, gl_deadline=None, need=None):
        asked.append((issue.day, need))
        return evaluated(gap_day(f"{issue:%Y-%m-%d}"))

    monkeypatch.setattr(R, "evaluate_issue", later)
    monkeypatch.setattr(R, "v4_archived_to", lambda: date(2026, 11, 16))
    backfill.fill_recent_gaps(season, INP, today=ISSUE.date())
    assert [d for d, need in asked if "glofas" in need] == [16]  # 17, 18 Nov: would be v5
    monkeypatch.setattr(R, "v4_archived_to", lambda: None)  # the form unread: every day asked
    asked.clear()
    backfill.fill_recent_gaps(season, INP, today=ISSUE.date())
    assert [d for d, need in asked if "glofas" in need] == [18, 17]  # 16 Nov: filled above


def test_the_version_line_says_when_v5_was_served_for_the_v4_request(monkeypatch):
    monkeypatch.setattr(R, "_VERSIONS", {"version_5_0": "Operational", "version_4_0": "Legacy"})
    monkeypatch.setattr(R, "_NOT_V4", {})
    assert "still served by EWDS alongside v5.0" in R.glofas_version_status(ISSUE.date())
    R._NOT_V4[ISSUE.date()] = "served v5"
    monkeypatch.setattr(R, "v4_archived_to", lambda: date(2026, 11, 8))
    line = R.glofas_version_status(ISSUE.date())
    assert "still served" not in line
    assert "lists v4.0 forecasts to 08 Nov" in line
    assert "19 Nov issue was not available as v4.0" in line
    monkeypatch.setattr(R, "v4_archived_to", lambda: None)
    assert "still lists v4.0" in R.glofas_version_status(ISSUE.date())


# --- the v4 check: EWDS serves v5 under the v4.0 name for an issue not archived as v4.0 ---------


def glofas_zip(path: Path, names: list[str]) -> None:
    import zipfile

    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        for n in names:
            z.writestr(n, b"")


V4_NAMES = ["data_version-4.0_control.nc", "data_version-4.0_perturbed.nc"]
V5_NAMES = ["data_version-5.0_control.nc", "data_version-5.0_perturbed.nc"]
SOON = datetime.now(UTC) + timedelta(hours=1)


@pytest.fixture
def ewds(monkeypatch, tmp_path):
    """glofas_issue against a fake EWDS: each request delivers a zip with `state["names"]` (the
    version a real delivery names) holding `state["fc"]`; `asked` counts the requests."""
    state = {"names": V4_NAMES, "fc": forecast({}), "asked": 0, "v4_to": None}
    monkeypatch.setattr(R, "GLOFAS_CACHE", tmp_path / "v4")
    monkeypatch.setattr(R, "_NUDGE", {})
    monkeypatch.setattr(R, "_NOT_V4", {})
    monkeypatch.setattr(R, "glofas_v4_gone", lambda issue=None: False)
    monkeypatch.setattr(R, "on_grid", lambda da: da)
    monkeypatch.setattr(R, "v4_archived_to", lambda: state["v4_to"])  # the form's v4.0 dates

    def download(issue, path, nudge=0, deadline=None, **k):
        state["asked"] += 1
        state.setdefault("nudges", []).append(nudge)
        if state.get("refuse"):
            raise RuntimeError("EWDS request failed")
        glofas_zip(path, state["names"])

    monkeypatch.setattr(feeds, "download_glofas", download)
    monkeypatch.setattr(feeds, "open_glofas", lambda path: state["fc"].expand_dims(issue=[ISSUE]))
    return state


def kept() -> list[str]:
    return sorted(p.name for p in R.GLOFAS_CACHE.glob("*"))


def test_a_delivery_that_says_v4_is_evaluated_and_kept(ewds):
    assert R.glofas_issue(ISSUE.date(), deadline=SOON) is not None
    assert kept() == ["glofas_fc_2026-11-19_19.zip"] and ewds["asked"] == 1
    assert R._cached(ISSUE.date()) is not None  # what the day's later tries read


def test_v5_served_under_the_v4_name_is_not_evaluated_nor_waited_for(ewds, quiet_feeds):
    ewds["names"] = V5_NAMES  # 9 and 10 Dec 2026
    with pytest.raises(R.NotV4, match=r"served GloFAS v5\.0 for the v4\.0 request"):
        R.glofas_issue(ISSUE.date(), deadline=SOON)
    assert kept() == []  # never where the cache reader looks
    # remembered for the process: the day's later tries ask nothing
    day = R.evaluate_issue(ISSUE.date(), fake_inputs(), live=True, gl_deadline=SOON)
    assert ewds["asked"] == 1
    g = day[day.source == "GloFAS version"]  # Teso and Elgon T2; Elgon T3 is rain
    assert set(g.zone) == {"teso_kyoga", "elgon"} and g.met.isna().all()
    assert g.detail.str.contains("served GloFAS v5.0", regex=False).all()
    assert daily.waiting_for(day) == set()  # the email does not wait for it


def test_v5_while_v4_is_archived_day_by_day_is_asked_for_again(ewds, quiet_feeds):
    # the form lists v4.0 to the day before: this issue's v4.0 may come later today
    ewds["names"], ewds["v4_to"] = V5_NAMES, ISSUE.date() - timedelta(days=1)
    with pytest.raises(R.NotV4, match=r"not on EWDS yet; listed to 18 Nov"):
        R.glofas_issue(ISSUE.date(), deadline=SOON)
    assert ISSUE.date() not in R._NOT_V4 and kept() == []
    day = R.evaluate_issue(ISSUE.date(), fake_inputs(), live=True, gl_deadline=SOON)
    assert ewds["asked"] == 2 and ewds["nudges"] == [0, 1]  # a new area: no cached v5 product
    g = day[day.zone == "teso_kyoga"]
    assert g.met.isna().all() and (g.source == "GloFAS").all()
    assert "GloFAS" in daily.waiting_for(day)  # the email waits, to WAIT_UNTIL_UTC
    ewds["names"] = V4_NAMES  # archived later the same day
    day = R.evaluate_issue(ISSUE.date(), fake_inputs(), live=True, gl_deadline=SOON)
    assert day[day.zone == "teso_kyoga"].met.notna().all() and kept()


def test_v5_while_v4_is_behind_or_unknown_is_not_waited_for(ewds, quiet_feeds):
    ewds["names"] = V5_NAMES
    for to in (ISSUE.date() - timedelta(days=3), None):  # behind, or the catalogue unread
        R._NOT_V4.clear()
        ewds["v4_to"] = to
        with pytest.raises(R.NotV4):
            R.glofas_issue(ISSUE.date(), deadline=SOON)
        assert ISSUE.date() in R._NOT_V4


def test_a_refused_issue_is_waited_for_however_far_behind_v4_is(ewds, quiet_feeds):
    # version_4_0_legacy, 15 Dec 2026: listed to 11 Dec, today's issue refused; the email waits
    # to WAIT_UNTIL_UTC all the same (the user's call, 15 Dec 2026)
    ewds["refuse"] = True
    for to in (ISSUE.date() - timedelta(days=4), ISSUE.date() - timedelta(days=1), None):
        ewds["v4_to"] = to
        assert R.glofas_issue(ISSUE.date(), deadline=SOON) is None
        assert ISSUE.date() not in R._NOT_V4 and kept() == []
    day = R.evaluate_issue(ISSUE.date(), fake_inputs(), live=True, gl_deadline=SOON)
    assert ewds["asked"] == 4 and "GloFAS" in daily.waiting_for(day)


def test_the_last_listed_issue_is_read_from_the_constraints(monkeypatch):
    rows = [
        {
            "system_version": ["version_4_0"],
            "year": ["2026"],
            "month": ["11", "12"],
            "day": ["1", "8", "31"],
        },
        {"system_version": ["version_5_0"], "year": ["2026"], "month": ["12"], "day": ["9"]},
        {
            "system_version": ["version_4_0_legacy"],
            "year": ["2027"],
            "month": ["01"],
            "day": ["09", "10", "11"],
        },
    ]

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return rows

    import requests

    monkeypatch.setattr(requests, "get", lambda *a, **k: Resp())
    assert feeds.glofas_last_issue("version_4_0") == date(2026, 12, 31)
    assert feeds.glofas_last_issue("version_5_0") == date(2026, 12, 9)
    assert feeds.glofas_last_issue("version_6_0") is None
    both = (feeds.GLOFAS_VERSION, feeds.GLOFAS_V4_LEGACY)  # run.v4_archived_to
    assert feeds.glofas_last_issue(both) == date(2027, 1, 11)


def test_a_delivery_without_a_version_is_not_evaluated(ewds):
    ewds["names"] = ["data_0.nc", "data_1.nc"]  # the old form's names
    with pytest.raises(R.NotV4, match=r"do not say v4\.0"):
        R.glofas_issue(ISSUE.date(), deadline=SOON)
    assert kept() == [] and ISSUE.date() not in R._NOT_V4  # asked (and checked) again later


def test_an_unreadable_delivery_is_not_kept(ewds, monkeypatch):
    def broken(path):
        raise OSError("truncated zip")

    monkeypatch.setattr(feeds, "open_glofas", broken)
    with pytest.raises(OSError):
        R.glofas_issue(ISSUE.date(), deadline=SOON)
    assert kept() == []


def test_a_partial_v4_delivery_is_not_kept(ewds):
    part = forecast({}).copy()
    part[10:] = np.nan
    ewds["fc"] = part
    q = R.glofas_issue(ISSUE.date(), deadline=SOON)
    assert ev.members_present(q) == 10 and kept() == []


def test_the_version_is_read_from_the_file_names(tmp_path):
    legacy = ["data_version-4.0-expver4_control.nc", "data_version-4.0-expver4_perturbed.nc"]
    cases = (
        (V4_NAMES, {"4.0"}),
        (legacy, {"4.0"}),  # version_4_0_legacy, 15 Dec 2026
        (V5_NAMES, {"5.0"}),
        (["data_0.nc"], set()),
    )
    for names, want in cases:
        glofas_zip(tmp_path / "x.zip", names)
        assert feeds.glofas_file_versions(tmp_path / "x.zip") == want


# --- GloFAS v5, for information ------------------------------------------------------------------


def v5_inputs(units=UNITS, cells=CELLS):
    inp = fake_inputs()
    inp.v5 = (units, cells)
    return inp


def test_the_v5_request_differs_from_the_v4_one_by_its_version_only():
    v4 = feeds.glofas_request(ISSUE.date())
    v5 = feeds.glofas_request(ISSUE.date(), version=feeds.GLOFAS_V5)
    assert v5.pop("system_version") == ["version_5_0"] and v4.pop("system_version") != v5
    assert v5 == v4


def test_v5_reads_teso_and_t2_on_the_v5_levels(monkeypatch):
    data = forecast({}).values.copy()
    data[:40, 2, 1, 1:3] = 8.0  # 40 of 51 members at 8: under the v4 levels (10), over the v5 (5)
    q = forecast({}).copy(data=data)
    monkeypatch.setattr(R, "glofas_v5_issue", lambda issue, deadline: q)
    low = UNITS.assign(threshold=5.0)
    v5 = R.evaluate_v5(ISSUE.date(), v5_inputs(low, CELLS.assign(level=5.0)))
    teso, t2 = v5[v5.zone == "teso_kyoga"], v5[v5.zone == "elgon"]
    assert teso.met.any() and set(teso.trigger) == {"IFRC/URCS EAP (GloFAS v5)"}
    assert t2.met.any() and t2.trigger.iloc[0].endswith(" on GloFAS v5")
    assert v5.source.str.startswith("GloFAS v5 forecast").all()
    v4 = R.evaluate_v5(ISSUE.date(), v5_inputs())  # the same forecast on the v4 levels
    assert not v4.met.any()


def test_v5_without_its_levels_makes_no_request(monkeypatch):
    inp = fake_inputs()

    class NoLevels:
        @property
        def v5(self):
            raise FileNotFoundError("teso_units_v5.parquet")

        def __getattr__(self, name):
            return getattr(inp, name)

    monkeypatch.setattr(R, "glofas_v5_issue", lambda *a: pytest.fail("requested"))
    v5 = R.evaluate_v5(ISSUE.date(), NoLevels())
    assert v5.met.isna().all() and set(v5.zone) == {"teso_kyoga", "elgon"}
    assert "GloFAS v5 levels failed" in v5.detail.iloc[0]


def test_v5_missing_or_partial_issue_is_not_evaluated(monkeypatch):
    monkeypatch.setattr(R, "glofas_v5_issue", lambda issue, deadline: None)
    v5 = R.evaluate_v5(ISSUE.date(), v5_inputs())
    assert v5.met.isna().all() and v5.detail.eq("GloFAS v5 issue not available").all()
    part = forecast({}).copy()
    part[10:] = np.nan
    monkeypatch.setattr(R, "glofas_v5_issue", lambda issue, deadline: part)
    v5 = R.evaluate_v5(ISSUE.date(), v5_inputs())
    assert v5.met.isna().all() and "incomplete (10 of 51" in v5.detail.iloc[0]


def test_v5_waits_until_its_deadline_and_keeps_its_own_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(R, "GLOFAS_CACHE_V5", tmp_path / "v5")
    monkeypatch.setenv("GLOFAS_OFFLINE", "true")
    monkeypatch.setattr(feeds, "download_glofas", lambda *a, **k: pytest.fail("offline"))
    assert R.glofas_v5_issue(ISSUE.date(), datetime.now(UTC) + timedelta(minutes=5)) is None
    monkeypatch.delenv("GLOFAS_OFFLINE")
    asked = []

    def submit(issue, path, deadline, version, nudge=0):
        asked.append((version, deadline, nudge))
        raise ConnectionError("not published")

    monkeypatch.setattr(feeds, "download_glofas", submit)
    monkeypatch.setattr(R, "_NUDGE_V5", {})
    by = datetime.now(UTC) + timedelta(minutes=20)
    assert R.glofas_v5_issue(ISSUE.date(), by) is None and asked == [("version_5_0", by, 0)]
    with pytest.raises(TimeoutError):
        R.glofas_v5_issue(ISSUE.date(), datetime.now(UTC) - timedelta(minutes=1))
    assert len(asked) == 1  # nothing submitted after the deadline
    # the v4 cache never reads a v5 file: another folder, another name
    assert R.GLOFAS_CACHE_V5.parent != R.GLOFAS_CACHE and not Path(
        "glofas5_fc_2026-11-19.zip"
    ).match("glofas_fc*.zip")


def test_a_v5_issue_asked_again_gets_a_new_area(monkeypatch, tmp_path):
    # EWDS serves a cached partial product back to an identical request, as for v4
    monkeypatch.setattr(R, "GLOFAS_CACHE_V5", tmp_path)
    monkeypatch.setattr(R, "_NUDGE_V5", {})
    nudges = []

    def submit(issue, path, nudge, **k):
        nudges.append(nudge)
        raise ConnectionError("not published")

    monkeypatch.setattr(feeds, "download_glofas", submit)
    for _ in range(2):
        R.glofas_v5_issue(ISSUE.date(), datetime.now(UTC) + timedelta(minutes=5))
    assert nudges == [0, 1]


def test_a_partial_v5_issue_is_not_kept(monkeypatch, tmp_path):
    monkeypatch.setattr(R, "GLOFAS_CACHE_V5", tmp_path)
    part = forecast({}).copy()
    part[10:] = np.nan
    monkeypatch.setattr(
        feeds, "download_glofas", lambda issue, path, **k: glofas_zip(path, V5_NAMES)
    )
    monkeypatch.setattr(feeds, "open_glofas", lambda path: part.expand_dims(issue=[ISSUE]))
    monkeypatch.setattr(R, "on_grid", lambda da: da)
    q = R.glofas_v5_issue(ISSUE.date(), datetime.now(UTC) + timedelta(minutes=5))
    assert ev.members_present(q) == 10 and list(tmp_path.iterdir()) == []


def test_a_v5_request_whose_files_do_not_say_v5_is_not_used(monkeypatch, tmp_path):
    monkeypatch.setattr(R, "GLOFAS_CACHE_V5", tmp_path)
    monkeypatch.setattr(R, "_NUDGE_V5", {})
    monkeypatch.setattr(
        feeds, "download_glofas", lambda issue, path, **k: glofas_zip(path, V4_NAMES)
    )
    monkeypatch.setattr(feeds, "open_glofas", lambda path: pytest.fail("opened"))
    assert R.glofas_v5_issue(ISSUE.date(), datetime.now(UTC) + timedelta(minutes=5)) is None
    assert list(tmp_path.iterdir()) == []


def v5_rows(met: bool) -> pd.DataFrame:
    d = day_table({"teso_kyoga": [met], "elgon": [met]})
    return d.assign(trigger=["IFRC/URCS EAP (GloFAS v5)", "T2 on GloFAS v5"], source="GloFAS v5")


def test_v5_is_never_in_the_email(daily_run):
    daily.main()
    assert "v5" not in daily_run  # notify.send gets no v5 rows
    assert "v5" not in notify.render.__code__.co_varnames


def test_v5_is_stored_after_the_email_and_never_fails_the_run(monkeypatch, daily_run):
    monkeypatch.setattr(R, "backfilled", lambda season, days=None: None)
    order = []
    monkeypatch.setattr(notify, "send", lambda d, s, **kw: order.append("email") or {"sent": False})
    monkeypatch.setattr(daily, "store_v5", lambda issue, inp: order.append("v5"))
    daily.main()  # a dry run stores nothing
    assert order == ["email"]
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("TEST_EMAIL", "true")
    monkeypatch.setattr(notify, "check_config", lambda: (False, True))
    for name in ("write", "append"):
        monkeypatch.setattr(R, name, lambda *a: None)
    monkeypatch.setattr(daily, "keep_fuller", lambda d, blob: d)
    monkeypatch.setattr(
        daily.backfill, "fill_recent_gaps", lambda season, inp, until=None, only=None: None
    )
    order.clear()
    daily.main()
    assert order == ["email", "v5"]


def test_store_v5_never_raises(monkeypatch):
    def broken(issue, inp):
        raise OSError("EWDS down")

    monkeypatch.setattr(R, "evaluate_v5", broken)
    monkeypatch.setattr(R, "write_v5", lambda v5: pytest.fail("stored"))
    daily.store_v5(ISSUE.date(), None)


def test_v5_never_waits_past_the_v4_glofas_deadline(monkeypatch):
    soon = datetime.now(UTC) + timedelta(minutes=5)
    monkeypatch.setattr(R, "glofas_deadline", lambda issue: soon)
    assert R.v5_deadline(ISSUE.date()) == soon  # 20 minutes would run past it
    late = datetime.now(UTC) - timedelta(minutes=1)  # EWDS held the v4 request to its deadline
    monkeypatch.setattr(R, "glofas_deadline", lambda issue: late)
    monkeypatch.setattr(feeds, "download_glofas", lambda *a, **k: pytest.fail("requested"))
    monkeypatch.setattr(R, "GLOFAS_CACHE_V5", Path("no-such-folder"))
    v5 = R.evaluate_v5(ISSUE.date(), v5_inputs())
    assert v5.met.isna().all() and "past the GloFAS v5 wait" in v5.detail.iloc[0]


def test_a_bad_v5_wait_setting_fails_the_v5_section_only(monkeypatch):
    monkeypatch.setenv("GLOFAS_V5_WAIT_MINUTES", "20m")
    with pytest.raises(ValueError):
        R.v5_deadline(ISSUE.date())  # raised inside evaluate_v5, which daily.store_v5 guards
    monkeypatch.setenv("GLOFAS_V5_WAIT_MINUTES", "")
    monkeypatch.setattr(R, "glofas_deadline", lambda issue: datetime.now(UTC) + timedelta(hours=1))
    assert R.v5_deadline(ISSUE.date()) - datetime.now(UTC) < timedelta(minutes=21)
