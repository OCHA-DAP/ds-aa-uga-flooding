"""Render and send the daily Uganda flood monitoring email (Listmonk, via ocha-relay).

Run modes, as in the team's email-testing convention (strict parsing, safe defaults):

  DRY_RUN=true       (default) render to monitoring/out/ and send nothing
  TEST_EMAIL=true    (default) send to the test list (LISTMONK_TEST_LIST_ID, default 103),
                     subject prefixed [TEST]
  LISTMONK_LIST_ID   the live list; required when TEST_EMAIL=false, refused otherwise

The email states what the data shows: per zone, met or not and the closest reading to its
threshold; the season so far; the dates of the data used and anything missing.
"""

from __future__ import annotations

import os
import time
from html import escape
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

OUT_DIR = Path(__file__).resolve().parent / "out"
ZONE_LABEL = {
    "teso_kyoga": "Teso / Lake Kyoga",
    "elgon": "Mount Elgon",
    "karamoja": "Karamoja",
    "adjumani": "Adjumani / Albert Nile",
}
ZONE_COLOR = {
    "teso_kyoga": "#1f6fb2",
    "elgon": "#c0392b",
    "karamoja": "#d68910",
    "adjumani": "#16a085",
}
# Zones whose trigger belongs to another organisation: (short name, name in full). The email
# shows our reading of it for information, in grey; whether it is met is for them to confirm.
PARTNER_LED = {
    "teso_kyoga": ("URCS", "the Uganda Red Cross Society (URCS)"),
    "elgon": ("FAO", "FAO"),
}
# Months a zone is out of its flood season (Pauline, 1 Dec 2026: Karamoja in November and
# December). It is still evaluated and shown; the email labels it.
OUT_OF_SEASON = {"karamoja": (11, 12)}
SEASON_START = (10, 1)  # the monitoring window opens on 1 October (run.SEASON_MONTHS)
# a season whose email counts from a later day (Pauline, 1 Dec 2026: the 2026 season from
# 16 November); readings before it are kept but not in the email
SEASON_START_BY_YEAR = {2026: (11, 16)}


def season_start(day) -> pd.Timestamp:
    """The day the email's season counts from, for the season of `day` (never after `day`: a
    re-run of an earlier day starts there)."""
    day = pd.Timestamp(day)
    return min(pd.Timestamp(day.year, *SEASON_START_BY_YEAR.get(day.year, SEASON_START)), day)


_MONTH = dict(
    enumerate(
        [
            "",
            "January",
            "February",
            "March",
            "April",
            "May",
            "June",
            "July",
            "August",
            "September",
            "October",
            "November",
            "December",
        ]
    )
)


def out_of_season(z: str, month: int) -> bool:
    return month in OUT_OF_SEASON.get(z, ())


def zones() -> list[str]:
    """Display order: our zones first, the partner-led (grey) zones last."""
    return [z for z in ZONE_LABEL if z not in PARTNER_LED] + [
        z for z in ZONE_LABEL if z in PARTNER_LED
    ]


TRUE = {"true", "1", "yes"}
FALSE = {"false", "0", "no"}


def env_flag(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if v is None or v == "":
        return default
    if v.strip().lower() in TRUE:
        return True
    if v.strip().lower() in FALSE:
        return False
    raise ValueError(f"{name}={v!r}: expected true or false")


# --- numbers -----------------------------------------------------------------------------------


def closeness(day: pd.DataFrame) -> pd.Series:
    """Per row, the reading as a share of its threshold (rain only for T3: the soil condition
    is reported beside it, not folded in). Negative readings count as 0."""
    r = (day.value / day.threshold).clip(lower=0)
    return r.where(day.met.notna())


RECENT_DAYS = 14  # the last two weeks, today included: gaps this recent keep a season cell
# yellow


def recent(dates: pd.Series, last) -> pd.Series:
    """Which of `dates` fall in the RECENT_DAYS issue days ending on `last`."""
    return pd.to_datetime(dates) > pd.Timestamp(last) - pd.Timedelta(days=RECENT_DAYS)


def season_table(season: pd.DataFrame) -> pd.DataFrame:
    """Per zone: first issue day met this season, issue days evaluated, issue days with gaps
    (all season, and in the last two weeks)."""
    last = season.issue_date.max()
    rows = []
    for z in zones():
        g = season[season.zone == z]
        met_days = sorted(g[g.met.eq(True)].issue_date.unique())
        gap_days = pd.Series(sorted(g[g.met.isna()].issue_date.unique()), dtype=object)
        rows.append(
            dict(
                zone=z,
                first_met=pd.Timestamp(met_days[0]) if met_days else None,
                days_met=len(met_days),
                days=g.issue_date.nunique(),
                days_evaluated=g[g.met.notna()].issue_date.nunique(),
                days_with_gaps=len(gap_days),
                recent_gaps=int(recent(gap_days, last).sum()) if len(gap_days) else 0,
            )
        )
    return pd.DataFrame(rows)


def plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def season_state(r) -> str:
    """First day met; "not evaluated" when no day had the data; otherwise "not met"."""
    if pd.notna(r.first_met):
        return "first met " + pd.Timestamp(r.first_met).strftime("%d %b")
    return "not met" if r.days_evaluated else "not evaluated"


MISSING_BAND = "#fff1c2"  # a lighter shade of the yellow _GAP cells


def chart(season: pd.DataFrame, path: Path, history: pd.DataFrame | None = None) -> Path:
    """The season from its first day with readings on or after season_start to the last day:
    the record plus history, readings calculated later (monitoring/backfill.py; with_later),
    drawn alike. A day in between with no reading is banded."""
    both = with_later(season, history)
    start = season_start(both.issue_date.max())
    both = both[both.issue_date >= start]
    s = both.assign(c=closeness(both))
    daily = s.groupby(["issue_date", "zone"]).c.max().unstack("zone")
    # every calendar day, so a day with no reading breaks the line instead of being bridged
    first = daily.index.min()  # the first day with readings on or after the season's start
    daily = daily.reindex(pd.date_range(first, daily.index.max(), freq="D"))
    fig, ax = plt.subplots(figsize=(8, 3.6), dpi=150)
    # data missing: a day with any zone not fully evaluated, or a day in the range with no run
    no_run = daily.index.difference(pd.DatetimeIndex(both.issue_date.unique()))
    gap_days = pd.DatetimeIndex(both[both.met.isna()].issue_date.unique()).union(no_run)
    half = pd.Timedelta(hours=12)
    for d in gap_days:  # a light band behind each such day
        ax.axvspan(d - half, d + half, color=MISSING_BAND, lw=0, zorder=0)
    for z in zones():
        label = ZONE_LABEL[z]
        if z in daily:
            partner = z in PARTNER_LED
            ax.plot(
                daily.index,
                daily[z] * 100,
                color=ZONE_COLOR[z],
                alpha=0.4 if partner else 1.0,
                lw=1.2 if partner else 1.8,
                marker="o",
                ms=2.5,
                label=(
                    f"{label} ({PARTNER_LED[z][0]})"
                    if partner
                    # the chart spans the season: say from when the zone is out of season
                    else f"{label} (out of season from {_MONTH[min(OUT_OF_SEASON[z])]})"
                    if out_of_season(z, daily.index.max().month)
                    else label
                ),
            )
            over = daily[z] >= 1
            if partner and over.any():  # a reading at its threshold is never drawn pale
                ax.plot(daily.index[over], daily[z][over] * 100, "o", color=ZONE_COLOR[z], ms=3.5)
    if len(gap_days):
        ax.fill_between([], [], color=MISSING_BAND, label="data missing")  # legend entry only
    # the days plotted, not the whole window: the record starts mid-season
    day1 = pd.Timedelta(days=1)
    lo, hi = daily.index.min() - day1, daily.index.max() + day1
    ax.set_xlim(lo, hi)
    ax.xaxis.set_major_locator(mdates.WeekdayLocator(byweekday=mdates.MO))
    ax.xaxis.set_minor_locator(mdates.DayLocator())
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d %b"))
    ax.axhline(100, color="#222", lw=1, ls="--")
    # x in axes units, set in from the y axis; y in data units, just above the line
    ax.text(
        0.015,
        102,
        "threshold",
        fontsize=9,
        va="bottom",
        color="#222",
        transform=ax.get_yaxis_transform(),
    )
    top = max(110.0, float(np.nanmax(daily.to_numpy()) * 100) * 1.05)
    ax.set_ylim(-top * 0.03, top)  # a reading of 0 sits just above the axis line, not under it
    ax.set_ylabel("closest reading, % of threshold", fontsize=9)
    ax.tick_params(labelsize=9)
    ax.spines[["top", "right"]].set_visible(False)
    ax.legend(
        fontsize=8,
        frameon=False,
        ncol=3,  # two rows: one row with the longer labels is wider than the plot
        columnspacing=1.2,
        handlelength=1.6,
        loc="upper left",
        bbox_to_anchor=(0, -0.12),
    )
    ax.set_title(
        "Each zone's closest reading to its threshold, by issue day",
        fontsize=11,
        loc="left",
        fontweight="bold",
    )
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, facecolor="white", bbox_inches="tight", pad_inches=0.15)  # keeps the legend
    plt.close(fig)
    return path


# --- text --------------------------------------------------------------------------------------


def _fmt(v: float, unit: str, dp: int = 0) -> str:
    """dp: extra decimals, for a reading that would otherwise round to its threshold."""
    if not np.isfinite(v):
        return "n/a"
    if unit == "households":
        return f"{v:,.0f} households"
    if unit == "share of members":
        return f"{v:.{dp}%} of members"
    if unit == "m":
        return f"{v:+.{2 + dp}f} m"
    if unit.startswith("mm in 72"):
        return f"{v:.{dp}f} mm in 72 h"
    if unit.startswith("mm in 5"):
        return f"{v:.{dp}f} mm in 5 days"
    return f"{v:.{2 + dp}f} {unit}"


def trigger_rows(day: pd.DataFrame) -> list[dict]:
    """One row per (zone, trigger) for the results table: the result, where it was met (or the
    closest place), its reading and threshold, and the detail line."""
    rows = []
    for z in ZONE_LABEL:
        g = day[day.zone == z].assign(c=closeness(day[day.zone == z]))
        for trig, t in g.groupby("trigger", sort=False):
            n_gap = int(t.met.isna().sum())
            if n_gap == len(t):
                rows.append(
                    dict(
                        zone=z,
                        trigger=trig,
                        state="not evaluated",
                        where="",
                        reading="n/a",
                        threshold="",
                        note=t.detail.iloc[0],
                        crossed=False,
                    )
                )
                continue
            met = t[t.met.eq(True)]
            # stable: among equal readings, keep the order evaluate gave (Teso: closest first)
            top = (
                (met if len(met) else t[t.met.notna()])
                .sort_values("c", ascending=False, kind="stable")
                .iloc[0]
            )
            if len(met):
                state = "MET"
            elif n_gap:
                state = f"not met ({n_gap} of {len(t)} places not evaluated)"
            else:
                state = "not met"
            reading, threshold = _fmt(top.value, top.unit), _fmt(top.threshold, top.unit)
            if reading == threshold and top.value != top.threshold:  # 39.7 vs 40.2 -> "40" twice
                reading, threshold = _fmt(top.value, top.unit, 1), _fmt(top.threshold, top.unit, 1)
            rows.append(
                dict(
                    zone=z,
                    trigger=trig,
                    state=state,
                    where=", ".join(met.place) if len(met) else f"{top.place} (closest)",
                    reading=reading,
                    threshold=threshold,
                    note=top.detail,
                    # reading at or over its threshold: true on a met row; on a "not met" row
                    # only when another condition failed (Elgon T3: rain over, soil too dry)
                    crossed=bool(top.value >= top.threshold),
                )
            )
    return rows


def data_dates(day: pd.DataFrame) -> list[str]:
    """Each product with the date of the data actually read (issue, run, file or pass)."""
    ok = day[day.met.notna()]
    out = []
    for label, mask in (
        ("GloFAS issue", ok.source.str.startswith("GloFAS")),
        ("CHIRPS3-GEFS issue", ok.source.str.startswith("CHIRPS3")),
        ("GEFS control run (00 UTC)", ok.source.str.startswith("GEFS control")),
        ("GFS and ICON runs (Open-Meteo)", ok.source.str.contains("Open-Meteo")),
    ):
        if mask.any():
            out.append(f"{label} {ok[mask].source_date.max()}")
    cpc = ok.detail.str.extract(r"CPC (\d{4}-\d{2}-\d{2})")[0].dropna()
    if len(cpc):
        out.append(f"CPC soil moisture {cpc.max()}")
    lake = ok[ok.trigger.str.startswith("Lake")]
    if len(lake):
        out.append(f"Lake Kyoga satellite pass {lake.source_date.iloc[0]}")
    return out


# Inline styles only: the email is read in Outlook, which ignores <style> blocks.
_TABLE = "border-collapse:collapse;font-size:13px;width:100%;max-width:760px"
_TH = (
    "text-align:left;padding:6px 8px;background:#eef2f6;border-bottom:1px solid #c9d1da;"
    "font-weight:bold"
)
_TD = "padding:6px 8px;border-bottom:1px solid #e3e6ea;vertical-align:top"
# Result cells: red = met, green = not met, yellow = not (fully) evaluated.
_MET = "background-color:#c62828;color:#ffffff;font-weight:bold"
# a trigger met earlier in the season (season table): pale, so only today's met reads as an alert
_SEASON_MET = "background-color:#f8dcda;color:#7f1d1d"
_NOT_MET = "background-color:#c8e6c9;color:#1b5e20"
_GAP = "background-color:#ffe08a;color:#5c4300;font-weight:bold"
_THRESHOLD = "font-style:italic;color:#555555"
# Rows of a partner-led zone are grey, except the result and reading cells, which keep their
# colour so that a met trigger still shows.
_PARTNER = "background-color:#f1f2f4;color:#5f6368;border-bottom-color:#d0d5db"


def _state_style(state: str) -> str:
    """Background for a result cell. "not met" with some places not evaluated is a gap, not a
    clean "not met", so it is yellow."""
    if state == "MET":
        return _MET
    if state.startswith("first met"):
        return _SEASON_MET
    if "not evaluated" in state:
        return _GAP
    return _NOT_MET if state == "not met" else ""


def _grey(z: str) -> str:
    """Style to append to a cell of zone z: grey if the zone is partner-led."""
    return f";{_PARTNER}" if z in PARTNER_LED else ""


def _zone_cell(z: str, style: str = "", attrs: str = "", month: int | None = None) -> str:
    """The zone's name; for a partner-led zone, in grey and with who confirms its trigger; for a
    zone out of its flood season that month, labelled so."""
    label = ZONE_LABEL[z]
    notes = []
    if month is not None and out_of_season(z, month):
        notes.append("out of season")
    if z in PARTNER_LED:
        notes.append(f"for information; confirm with {PARTNER_LED[z][0]}")
    if notes:
        label += f"<br><span style='font-size:11px;font-weight:normal'>{'; '.join(notes)}</span>"
    return f"<td{attrs} style='{_TD}{style}{_grey(z)}'>{label}</td>"


def _and(items: list[str]) -> str:
    return ", ".join(items[:-1]) + " and " + items[-1] if len(items) > 1 else "".join(items)


def partner_note() -> str:
    """Which zones are in grey, and who confirms their triggers. A one-cell table: Outlook
    ignores padding and borders on a paragraph."""
    if not PARTNER_LED:
        return ""
    names = _and([ZONE_LABEL[z] for z in PARTNER_LED])
    whose = _and([f"{full} for {ZONE_LABEL[z]}" for z, (_, full) in PARTNER_LED.items()])
    return (
        f"<table cellpadding='0' cellspacing='0' style='{_TABLE};margin:0 0 12px'><tr>"
        "<td style='background-color:#f1f2f4;color:#333333;padding:8px 10px;"
        f"border-left:4px solid #9aa0a6;font-size:14px'>{names} are in grey because other "
        f"organisations are responsible for their triggers: {whose}. The readings for these "
        "zones are for information only. Whether a trigger there is met or not met should be "
        "confirmed with that zone's organisation.</td></tr></table>"
    )


def _shown(z: str, state: str) -> str:
    """A met trigger in a partner-led zone is shown as provisionally met: the partner confirms."""
    if z in PARTNER_LED:
        if state == "MET":
            return "provisionally met"
        if state.startswith("first met"):
            return "first provisionally met" + state.removeprefix("first met")
    return state


def _days_text(days: pd.Series) -> str:
    """Issue days in words, consecutive days as one run: '1 to 23 November and 5 December'."""
    ds = sorted(pd.to_datetime(days.unique()))
    runs = [[ds[0], ds[0]]]
    for d in ds[1:]:
        if d - runs[-1][1] == pd.Timedelta(days=1):
            runs[-1][1] = d
        else:
            runs.append([d, d])

    def one(a: pd.Timestamp, b: pd.Timestamp) -> str:
        if a == b:
            return f"{a.day} {a:%B}"
        return (
            f"{a.day} to {b.day} {b:%B}"
            if a.month == b.month
            else f"{a.day} {a:%B} to {b.day} {b:%B}"
        )

    return _and([one(a, b) for a, b in runs])


def _table(head: list[str], body: str) -> str:
    th = "".join(f"<th style='{_TH}'>{h}</th>" for h in head)
    return f"<table cellpadding='0' cellspacing='0' style='{_TABLE}'><tr>{th}</tr>{body}</table>"


def with_later(season: pd.DataFrame, history: pd.DataFrame | None) -> pd.DataFrame:
    """The record plus the readings calculated later (history), for the email's season table and
    chart: whole days the job did not run, and the places it could not evaluate on a day it ran.
    Every reading the job made on the day is kept (a later fill can re-read a trigger at every
    place, with a different input date); the record files are never changed."""
    if history is None or not len(history):
        return season
    key = ["issue_date", "zone", "trigger"]
    not_run = history[~history.issue_date.isin(season.issue_date.unique())]
    gap = season.met.isna()
    gap_keys = pd.MultiIndex.from_frame(season.loc[gap, key].drop_duplicates())
    later = history[history.set_index(key).index.isin(gap_keys) & history.met.notna()]
    have = pd.MultiIndex.from_frame(season.loc[~gap, [*key, "place"]].drop_duplicates())
    later = later[~later.set_index([*key, "place"]).index.isin(have)]
    done = pd.MultiIndex.from_frame(later[key].drop_duplicates())
    empty = gap & season.set_index(key).index.isin(done)
    return pd.concat([season[~empty], later, not_run], ignore_index=True)


def season_html(season: pd.DataFrame) -> str:
    """The season from its first day with readings on or after season_start: the record plus the
    readings calculated later (with_later)."""
    last = pd.Timestamp(season.issue_date.max())
    season = season[season.issue_date >= season_start(last)]
    # from the first day with readings (the heading's start): a day after it in the last two
    # weeks with no reading of a zone is missing
    start = pd.Timestamp(season.issue_date.min())
    window = pd.date_range(max(start, last - pd.Timedelta(days=RECENT_DAYS - 1)), last, freq="D")
    gaps = season[season.met.isna() & recent(season.issue_date, last)]
    rows = ""
    for r in season_table(season).itertuples():
        state = season_state(r)
        # a day in the last two weeks with no reading of the zone at all is a gap like a
        # trigger not evaluated
        seen = pd.DatetimeIndex(season.loc[season.zone == r.zone, "issue_date"].unique())
        missing = window.difference(seen)
        days = pd.DatetimeIndex(gaps.loc[gaps.zone == r.zone, "issue_date"].unique()).union(missing)
        # "not met" is green only if every day of the last two weeks has its readings: a day
        # without them could have been a day the trigger was met. Older gaps are not shown,
        # so one bad day does not keep the cell yellow all season.
        style = _GAP if state == "not met" and len(days) else _state_style(state)
        why = (
            "<br><span style='font-size:11px;font-weight:normal'>readings missing for "
            f"{_days_text(days.to_series())}</span>"
            if style == _GAP and state == "not met"
            else ""
        )
        rows += (
            f"<tr>{_zone_cell(r.zone, month=last.month)}"
            f"<td style='{_TD};{style}'>{_shown(r.zone, state)}{why}</td>"
            f"<td style='{_TD}{_grey(r.zone)}'>{r.days_met}</td></tr>"
        )
    return _table(["Zone", "Season so far", "Days met"], rows)


def results_html(day: pd.DataFrame) -> str:
    rows = trigger_rows(day)
    month = pd.Timestamp(day.issue_date.iloc[0]).month
    body = ""
    for z in zones():
        zr = [r for r in rows if r["zone"] == z]
        g = _grey(z)
        for i, r in enumerate(zr):
            zone_cell = (
                _zone_cell(z, ";font-weight:bold", f" rowspan='{2 * len(zr)}'", month)
                if i == 0
                else ""
            )
            last = i == len(zr) - 1
            sep = "" if last else ";border-bottom:none"
            # the reading takes the result's colour; the threshold is italic and grey, so the
            # two are told apart at a glance. A reading over its threshold on a row that is not
            # met (another condition failed, given in the note) is left unfilled, not green.
            st = _state_style(r["state"])
            rst = g.lstrip(";") if r.pop("crossed") and r["state"] != "MET" else st
            r["state"] = _shown(z, r["state"])
            r = {k: escape(str(v)) for k, v in r.items()}
            nw = "border-bottom:none;white-space:nowrap"
            body += (
                f"<tr>{zone_cell}"
                f"<td style='{_TD};border-bottom:none{g}'>{r['trigger']}</td>"
                # nowrap keeps "not met" on one line; a long state ("not met (1 of 9
                # places not evaluated)") wraps
                f"<td style='{_TD};{nw if '(' not in r['state'] else 'border-bottom:none'};"
                f"{st}'>{r['state']}</td>"
                f"<td style='{_TD};border-bottom:none{g}'>{r['where']}</td>"
                f"<td style='{_TD};{nw};{rst}'>{r['reading']}</td>"
                f"<td style='{_TD};{nw};{_THRESHOLD}{g}'>{r['threshold']}</td></tr>"
                f"<tr><td colspan='5' style='{_TD}{sep};padding-top:0;font-size:11px;"
                f"color:#666{g}'>{r['note']}</td></tr>"
            )
    return _table(["Zone", "Trigger", "Result", "Where", "Reading", "Threshold"], body)


def render(
    day: pd.DataFrame,
    season: pd.DataFrame,
    chart_url: str,
    version_note: str = "",
    history: pd.DataFrame | None = None,
    later: pd.DataFrame | None = None,
) -> tuple[str, str]:
    """history: readings calculated later (whole days the job did not run, and triggers a run
    could not evaluate), drawn on the chart with the record. later: the same for the season table
    (default: history). Both count with the record (with_later), so the email covers the season
    from 1 October; it does not say which readings were calculated later."""
    issue = pd.Timestamp(day.issue_date.iloc[0])
    zmet = [z for z in zones() if day[day.zone == z].met.eq(True).any()]
    zgap = [z for z in zones() if z not in zmet and day[day.zone == z].met.isna().any()]
    own = ", ".join(ZONE_LABEL[z] for z in zmet if z not in PARTNER_LED)
    partner = ", ".join(ZONE_LABEL[z] for z in zmet if z in PARTNER_LED)
    if own and partner:
        head = f"Trigger met: {own}; provisionally met: {partner}"
    elif own:
        head = f"Trigger met: {own}"
    elif partner:
        head = f"Provisionally met: {partner}"
    elif zgap:
        head = "No trigger met; not fully evaluated: " + ", ".join(ZONE_LABEL[z] for z in zgap)
    else:
        head = "No zone trigger met"
    subject = f"Uganda floods | {issue:%d %b %Y} | {head}"

    sources = data_dates(day)
    h = "style='font-size:15px;margin:20px 0 6px'"
    caption = "Paler lines: zones shown for information." if PARTNER_LED else ""
    caption += " For a trigger with a rain and a soil-moisture condition, the chart shows the rain."
    table = with_later(season, history if later is None else later)
    # from the season's start, or from the first day with readings if the season holds no
    # earlier ones (the backfill store could not be read): never days the table lacks
    first = table.issue_date[table.issue_date >= season_start(issue)].min()
    start = max(season_start(issue), pd.Timestamp(first))
    body = f"""
<p style='font-size:16px'><b>{head}</b> for the forecasts issued on {issue.day} {issue:%B %Y}.</p>
{partner_note()}
<h3 {h}>Season so far: {start.day} {start:%B} to {issue.day} {issue:%B}</h3>
{season_html(table)}
<p style='margin:12px 0 0'><img src='{chart_url}' width='760'
alt='closest reading to threshold by zone' style='width:100%;max-width:760px;height:auto'></p>
<p style='font-size:12px;color:#666;margin-top:0;max-width:760px'>{caption.strip()}</p>
<h3 {h}>Today's results</h3>
{results_html(day)}
<p style='font-size:12px;color:#666;margin-top:16px;max-width:760px'>Data used: {" | ".join(sources)}.<br>
Teso and Mount Elgon: the IBF portal's rule and FAO's draft triggers, rebuilt from open data;
the readings are not the partners' own. Karamoja and Adjumani: draft thresholds. GloFAS thresholds: v4.
{escape(version_note)}</p>
"""
    return subject, body


# --- send --------------------------------------------------------------------------------------


def _list_id(name: str, default: str | None = None) -> int | None:
    v = (os.getenv(name) or default or "").strip()
    if not v:
        return None
    if not v.isdigit():
        raise SystemExit(f"{name}={v!r}: expected a Listmonk list id")
    return int(v)


def target_list(test: bool) -> int:
    """The list this run sends to; refuses the unsafe combinations."""
    if test:
        list_id = _list_id("LISTMONK_TEST_LIST_ID", "103")
        if list_id == _list_id("LISTMONK_LIST_ID"):
            raise SystemExit("LISTMONK_TEST_LIST_ID is the live list: refusing a test send")
        return list_id
    list_id = _list_id("LISTMONK_LIST_ID")
    if list_id is None:
        raise SystemExit("TEST_EMAIL=false needs LISTMONK_LIST_ID (no live list is set)")
    return list_id


def check_config() -> tuple[bool, bool]:
    """Parse the run mode and check the send settings before any waiting or writing, so a
    mistake fails the run at the start, not hours later with nothing sent. (DRY_RUN, TEST_EMAIL)"""
    dry = env_flag("DRY_RUN", True)
    test = env_flag("TEST_EMAIL", True)
    if not dry:
        target_list(test)
        from ocha_relay.listmonk import ListmonkClient

        ListmonkClient.from_env()  # missing Listmonk credentials fail here
    return dry, test


def send(
    day: pd.DataFrame,
    season: pd.DataFrame,
    on_live_send=None,
    version_note: str = "",
    history: pd.DataFrame | None = None,
    later: pd.DataFrame | None = None,
) -> dict:
    """on_live_send(record) is called as soon as Listmonk accepts a live send, before the
    delivery check, so the caller can record it: a failure after that point must not lead a
    re-run to send the live email again. history, later: see render()."""
    dry = env_flag("DRY_RUN", True)
    test = env_flag("TEST_EMAIL", True)
    issue = pd.Timestamp(day.issue_date.iloc[0])
    print(f"email mode: DRY_RUN={dry} TEST_EMAIL={test}")
    png = chart(season, OUT_DIR / f"uga_floods_{issue:%Y-%m-%d}.png", history)
    if dry:
        subject, body = render(day, season, png.name, version_note, history, later)
        html = OUT_DIR / f"uga_floods_{issue:%Y-%m-%d}.html"
        html.write_text(f"<h2>{subject}</h2>{body}", encoding="utf-8")
        print(f"dry run: wrote {html}")
        return {"sent": False, "subject": subject, "html": str(html)}

    from ocha_relay.listmonk import ListmonkClient

    list_id = target_list(test)
    client = ListmonkClient.from_env()
    url = client.upload_media(png.read_bytes(), png.name)
    subject, body = render(day, season, url, version_note, history, later)
    name = f"uga-floods-{issue:%Y-%m-%d}"
    if test:
        subject, name = f"[TEST] {subject}", f"[test] {name}"
    cid = client.create_campaign(name=name, subject=subject, body=body, list_ids=[list_id])
    client.send_campaign(cid, skip_confirmation=True)
    print(f"sent campaign {cid} to list {list_id}: {subject}")
    out = {"sent": True, "campaign": cid, "list": list_id, "subject": subject, "test": test}
    if not test and on_live_send is not None:
        on_live_send(out)
    try:
        return out | verify_delivery(client, cid)
    except Exception as err:  # noqa: BLE001 - the email is out; the check only adds to the record
        print(f"WARNING campaign {cid}: delivery check failed ({type(err).__name__}: {err})")
        return out | {"delivered": False, "status": f"check failed: {type(err).__name__}"}


def verify_delivery(client, cid: int, attempts: int = 12, delay: float = 5.0) -> dict:
    """Poll the campaign until Listmonk reports every message sent. The shared instance has
    marked campaigns finished with nothing sent and no email received (Aug 2026), and also
    reported 0 sent for an email that did arrive (19 Nov 2026): the result is logged and kept
    with the send record, as a prompt to check, not as proof either way."""
    sent = to_send = 0
    status = ""
    for _ in range(attempts):
        time.sleep(delay)
        c = client.get_campaign(cid)
        c = c.get("data", c)
        sent, to_send, status = c.get("sent", 0), c.get("to_send", 0), c.get("status", "")
        if to_send and sent >= to_send:
            print(f"campaign {cid}: delivered to {sent}/{to_send}")
            return {"delivered": True, "delivered_to": sent, "to_send": to_send}
    print(
        f"WARNING campaign {cid}: {sent}/{to_send} delivered after {attempts * delay:.0f} s (status {status})"
    )
    return {"delivered": False, "delivered_to": sent, "to_send": to_send, "status": status}
