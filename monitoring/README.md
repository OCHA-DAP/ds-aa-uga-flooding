# Uganda flood trigger monitor

Daily check of the four zone triggers in the October to December window, on the live products.

| zone | trigger | live product | published |
|---|---|---|---|
| Teso / Lake Kyoga | IFRC/URCS EAP as the IBF portal computes it: per admin area (levels 2 to 4), 60 % of 51 members over the zonal max of the official 5-year map | GloFAS forecast v4.0 (EWDS `cems-glofas-forecast`) | daily; EWDS queue from minutes to hours |
| Mount Elgon | the partner's draft triggers, as backtested in `analysis/elgon_exposure_trigger.py` and `analysis/existing_triggers.py` (parameters from the private config) | GloFAS forecast v4.0; GEFS control run, 00 UTC, 0.25 deg (NOAA, the series the rain backtest used); NOAA CPC soil moisture | GEFS about 04:30 UTC; CPC about 2 days behind |
| Karamoja | CHIRPS3-GEFS 5-day district mean against each district's v3 threshold, any of nine | CHIRPS3-GEFS (CHC) | about 09:20 UTC |
| Adjumani / Albert Nile | Lake Kyoga 180-day rise OR CHIRPS3-GEFS 5-day district mean, v3 thresholds | NASA Global Water Monitor; CHIRPS3-GEFS | lake passes every 10 days, about a week behind |

GloFAS version: every GloFAS threshold here was fitted on v4, so each request names v4.0. Since
the EWDS form of 10 Dec 2026, v5.0 is the operational version and v4.0 a legacy one (EWDS: v4.0
is produced for 10 months after the v5.0 release). Since the form of 14 Dec 2026, v4.0 has two
names by issue date: `version_4_0` to 8 Dec 2026 (`feeds.GLOFAS_VERSION`) and
`version_4_0_legacy` from 9 Dec (`feeds.GLOFAS_V4_LEGACY`; `feeds.v4_version` picks one).
`version_4_0` asked for a later issue was served with the v5.0 forecast (11 Dec 2026). The
delivered files say which (`data_version-4.0_*.nc`, `data_version-4.0-expver4_*.nc` for the
legacy name, or `data_version-5.0_*.nc`), so each issue is checked (`run.check_v4`) and kept only
if it is v4.0. The legacy name is archived some days after the issue (15 Dec 2026: listed to
11 Dec). An issue EWDS refuses (not archived yet) is asked for again through the day, and the
email waits for it to `WAIT_UNTIL_UTC`, however far behind the form is. An issue served as
another version is asked for again the same way while the EWDS form lists v4.0 to within two
days of it (`run.V4_ARCHIVE_LAG`); while v4.0 is further behind, or the form cannot be read,
Teso and the Elgon GloFAS trigger are reported not evaluated, the email does not wait for them,
and the issue is not asked for again that day. Earlier days are asked for again by the daily gap fill until EWDS adds them. Once v4.0
leaves the form, both GloFAS triggers are reported not evaluated, the email still goes out, and
the job then fails so its failure mail goes out. Refit the GloFAS thresholds on a version EWDS
serves before relying on them again.

GloFAS v5, for information: after the email is sent, the run asks for the v5.0 issue and stores
Teso and Elgon T2 on it in `private/monitoring/glofas_v5/{issue}.parquet`, never in the record,
the season or the email. The restricted page (`pipeline/build_monitoring_page.py`) shows them in
its last section, "GloFAS v5, for information". Teso reads ECMWF's v5 5-year return-level map
(`flood_threshold_glofas_v5_rl_5.0.nc`, CEMS "Auxiliary Data" page) as it reads the v4 one;
Elgon T2 reads the partner's return period refitted on the v5 reanalysis. The request waits at
most `GLOFAS_V5_WAIT_MINUTES` (default 20), never past the v4 GloFAS deadline. No backfill.

Code: `feeds.py` (one reader per product), `evaluate.py` (the rules), `run.py` (one issue, or a
replay), `notify.py` (email), `daily.py` (the job), `static.py` (fixed inputs, built once).

The Elgon partner's parameters, districts and labels are read at run time from the private
config on the dev blob, never from this folder. Outputs that carry them are written under
`private/`. The Karamoja and Adjumani thresholds are read from `monitoring/config/thresholds.csv`
on the dev blob.

## Run

```bash
uv run python monitoring/static.py                          # once, or after a threshold change
uv run python monitoring/static.py v5                       # the v5 levels (v5 map + reanalysis local)
uv run python monitoring/run.py 2026-10-01 2026-11-18       # replay a range (archived feeds)
uv run python monitoring/daily.py                           # today; DRY_RUN=true by default
uv run python monitoring/backfill.py 2026-11-17             # a day not run, or its gaps
```

`backfill.py` works out one issue day the daily job did not run, or, on a day it ran, only the
triggers it could not evaluate (one day per process; it refuses today or later, and a day the job
evaluated in full). The readings the job made on the day are never replaced, and only the
sources of the missing triggers are read again. The scheduled run does the second part itself
(not in a dry run or a re-run of a past day): it gives each earlier issue day of the season with
a trigger not evaluated one more try, newest first (GloFAS only up to the last issue the EWDS
form lists for v4.0 under either name), just before the email, so that email's season table and
chart have it (CHC posted the 13 to 16 Dec 2026 CHIRPS3-GEFS files after that day's cutoff).
The CHIRPS3-GEFS rain of every day is tried first, then the other sources. This fill is capped at
`PRE_EMAIL_FILL_MINUTES` (default 15): no day is started and no GloFAS request waits past the cap
(a day's other sources have no deadline of their own, so the email can go a few minutes after
it), and what the cap cut short is tried again after the email, so the next day's chart has it.
Each GloFAS request waits 20 minutes at most, and at most to the cap before the email; once one
uses the whole 20 minutes, the run asks EWDS for no more. No day is started later than 7 hours after the job's start. The email's chart and season table both cover the season
from its start (`notify.season_start`: 1 October, or a later day for a given year; 16 November in
2026; "Season so far: 16 November to <issue day>"): the record plus every reading
calculated later, without saying which ones were (`notify.with_later`: days the job did not run, and the places it could not
evaluate on a day it ran, never replacing a reading it made). A day of the last two weeks with no
reading of a zone shows as "readings missing". October 2026, before the job started, was calculated
with `backfill.py`. The record files (`daily/`, `season/`) are never changed. Zones out of their
flood season that month (`notify.OUT_OF_SEASON`: Karamoja in November and December) are still
evaluated and labelled "out of season". A day not run
is stored only with every trigger evaluated, and a filled trigger only with every place
evaluated; if a product is missing from the archive for good, that gap stays in the chart.

`daily.py` flags: `DRY_RUN` (default true: render to `monitoring/out/`, send and write nothing),
`TEST_EMAIL` (default true: `[TEST]` subject, to `LISTMONK_TEST_LIST_ID`, default 103; the prod job
uses 150), `LISTMONK_LIST_ID` (live list, required
when `TEST_EMAIL=false`), `MONITORING_DATE`, `WAIT_UNTIL_UTC` (default 15:45),
`GLOFAS_V5_WAIT_MINUTES` (default 20).

## Blob (dev, `ds-aa-uga-flooding/`)

- `private/monitoring/daily/{issue}.parquet`: one row per zone, trigger and place
- `private/monitoring/season/{year}.parquet`, `{year}_zones.parquet`: the season so far
- `private/monitoring/sent/{issue}.json`: a live email went out for that issue
- `private/monitoring/replay/`: replays (`run.py`), kept apart from the operational record
- `private/monitoring/backfill/`: calculated later (`backfill.py`): days the job did not run, and
  triggers a run could not evaluate; chart only
- `private/monitoring/glofas_v5/{issue}.parquet`: the email's GloFAS v5 section (not the record)
- `monitoring/static/teso_units.parquet`, `monitoring/config/thresholds.csv`,
  `private/monitoring/elgon_t2_cells.parquet`: fixed inputs; `teso_units_v5.parquet` and
  `elgon_t2_cells_v5.parquet` beside them: the v5 levels

## Databricks

`databricks.yml` defines `uga_flood_monitoring` (10:00 UTC, Oct to Dec). It waits for the day's
data until 15:45 UTC, and for a GloFAS request EWDS has already accepted until 17:30 UTC
(`glofas_deadline_utc`), so the email can arrive as late as about 17:30 UTC. The GloFAS v5 wait
(up to 20 minutes) never runs past that deadline. Defaults are safe:
`dry_run` true, `test_email` true. Only the prod target sends live, to Listmonk list 148
"Uganda Monitoring". A dev deploy with its defaults cannot; a manual run with overridden
parameters can, so check the parameters before "Run now".

Before re-running a failed live run, look in Listmonk for a campaign named `uga-floods-{issue}`
(a test send is `[test] uga-floods-{issue}`). If it is running or finished, treat the email as
sent and do not re-run live; Listmonk's own sent count is not reliable either way. A re-run with
`test_email=true` sends `[TEST]` to list 150 only. Set `monitoring_date` to the failed issue day,
since it defaults to the day the run starts. Only one run goes at a time (`max_concurrent_runs:
1`), so a manual run still going at 10:00 UTC holds up that day's scheduled run.
