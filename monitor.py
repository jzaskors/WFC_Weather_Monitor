#!/usr/bin/env python3
"""
WFC West Harbor weather monitor.

Checks live conditions every ~10 minutes and emails (and texts, if Twilio is
set up) when paddle rentals or sailing programs should HALT, and again when
they clear.

Two states only ("two_state": true in the site file)
  Staff are only ever told HALT or CLEAR. There is no CAUTION for them to
  judge. Each activity has two numbers per measure in the site file:
    *_stop     the HALT line. Reaching it halts at once.
    *_caution  the RESUME line, never shown to staff. A HALT holds until
               every reading has been below it for clear_confirm_runs runs
               in a row. The gap between the two stops a wind hovering at the
               line from sending HALT, CLEAR, HALT all day.
  When wind climbs from below into the zone between the two lines, a
  heads-up goes to the manager only (the MANAGER_TO secret): never to the
  staff list, never by text, and at most once per headsup_gap_min.

How it decides
  The rules live in wxcore/ and the WFC settings live in sites/wfc.json:
  limits, offshore arc, hours, stations, and NWS routing. Edit limits there,
  never in this file. This file only fetches data, sends messages, and
  remembers state between runs.

Live wind: every station, weighted
  Every switched-on station in sites/wfc.json is read on every run and blended
  into one reading by its "weight" (the WFC dock station highest). Readings
  from exposed stations (the buoys) are first brought down by their
  exposure_offset_kn. Sustained wind and direction are weighted averages. The
  gust is a weighted average too, but never lower than the strongest gust
  measured at a station marked "harbor": a real gust at the dock is not
  averaged away by a calmer reading miles off. Every alert lists each
  station's own reading under the blended one.

What it does when things go wrong
  - A station is down: the blend carries on with the ones that answered, and
    the alert says so if the missing one carries real weight.
  - No wind data at all: holds the last call. It never sends an all-clear
    because data went missing.
  - An alert fails to send: doesn't record it as sent, so the next run
    tries again.
  - A source stays down for several runs: one "monitor degraded" email, then
    one "back to normal" email when it recovers.
  - The monitor stops running entirely: the optional dead-man's switch
    (HEALTHCHECK_URL) emails you when the pings stop.

State is kept in state.json between runs (committed back by the workflow).
"""

from __future__ import annotations

import json
import math
import os
import re
import smtplib
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, parseaddr
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import requests

from wxcore import (Conditions, Observation, LEVEL_WORD, ORDER, advance, assess,
                    in_operating_hours, load_site)
from wxcore.engine import Lightning, lightning_active, wind_findings
from wxcore.ahead import ahead_from_hourly, parse_hourly

ROOT = Path(__file__).resolve().parent
SITE = load_site(os.environ.get("SITE_FILE") or ROOT / "sites" / "wfc.json")
TZ = ZoneInfo(SITE.timezone)
try:
    RAW_SITE = json.loads(Path(os.environ.get("SITE_FILE") or ROOT / "sites" / "wfc.json").read_text())
except Exception:
    RAW_SITE = {}
# Two states: staff see only HALT and CLEAR; the caution numbers become the
# hidden resume line. See the note at the top of this file.
TWO_STATE = RAW_SITE.get("two_state") is True
try:
    HEADSUP_GAP_MIN = float(RAW_SITE.get("headsup_gap_min", 120))
except (TypeError, ValueError):
    HEADSUP_GAP_MIN = 120.0
STATE_FILE = ROOT / "state.json"
STATUS_FILE = ROOT / "status.json"
STATE_VERSION = 2

USER_AGENT = "WFC-weather-monitor (ops@thewaterfrontcenter.org)"
HTTP = requests.Session()
HTTP.headers.update({"User-Agent": USER_AGENT})
HTTP_ATTEMPTS = 2          # one retry per request
RETRY_DELAY_S = 3
# Whole-run budget for fetching. Once spent, no retries and short timeouts, so
# a total outage finishes well inside the workflow's time limit and state is
# always saved.
FETCH_BUDGET_S = 180
_run_started = time.monotonic()


def budget_left() -> float:
    return FETCH_BUDGET_S - (time.monotonic() - _run_started)
SEND_ATTEMPTS = 2
# DRY_RUN=1: run every real check and print what WOULD be sent, but send
# nothing, ping nothing, and leave state.json untouched. Safe to run any time.
DRY_RUN = os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes")

# Sagamore YC WeatherLink fetcher (sagamore.py, same folder, lowercase name).
try:
    from sagamore import fetch_sagamore, SagamoreUnavailable
except Exception as _e:
    print(f"!!! sagamore module unavailable ({_e}); Sagamore will be skipped. "
          f"The file must be named lowercase 'sagamore.py' — the runner is case-sensitive.")
    fetch_sagamore, SagamoreUnavailable = None, Exception

# WeatherFlow Tempest fetcher (tempest.py, same folder, lowercase name).
try:
    from tempest import fetch_tempest, fetch_lightning, TempestUnavailable
except Exception as _e:
    print(f"!!! tempest module unavailable ({_e}); Tempest stations will be skipped. "
          f"The file must be named lowercase 'tempest.py'.")
    fetch_tempest, fetch_lightning, TempestUnavailable = None, None, Exception

# Trend outlook (outlook.py, same folder). Optional: without it the emails
# simply carry no outlook section.
try:
    import outlook
except Exception as _e:
    print(f"!!! outlook module unavailable ({_e}); emails will carry no trend outlook.")
    outlook = None

# Weather Underground station fetcher (wunderground.py, same folder, lowercase name).
try:
    from wunderground import fetch_wu, nearby_stations, WUUnavailable
except Exception as _e:
    print(f"!!! wunderground module unavailable ({_e}); Weather Underground stations will be "
          f"skipped. The file must be named lowercase 'wunderground.py'.")
    fetch_wu, nearby_stations, WUUnavailable = None, None, Exception

# Conditions graphic (render_conditions.py + Pillow). Optional: alerts still
# go out as HTML + text without it.
try:
    from render_conditions import render_conditions_png
except Exception as _e:
    print(f"render_conditions unavailable ({_e}); alerts will have no graphic")
    render_conditions_png = None


def now_local() -> datetime:
    return datetime.now(TZ)


def log(msg: str) -> None:
    print(msg, flush=True)


# ============================================================================
# Fetching
# ============================================================================
class SourceError(Exception):
    """A source could not supply usable data; the message says why."""


def http_get(url, *, params=None, timeout=20, headers=None):
    """GET with one retry. Raises SourceError with a readable reason."""
    last = None
    for attempt in range(1, HTTP_ATTEMPTS + 1):
        left = budget_left()
        if left <= 0 and attempt > 1:
            break
        try:
            r = HTTP.get(url, params=params, timeout=max(3, min(timeout, left)), headers=headers)
            r.raise_for_status()
            return r
        except requests.RequestException as e:
            last = e
            if attempt < HTTP_ATTEMPTS and budget_left() > RETRY_DELAY_S + 3:
                time.sleep(RETRY_DELAY_S)
            else:
                break
    raise SourceError(f"{type(last).__name__}: {last}")


def http_json(url, **kw):
    r = http_get(url, **kw)
    try:
        return r.json()
    except ValueError:
        raise SourceError(f"not JSON (HTTP {r.status_code}): {r.text[:100]!r}")


# --- Open-Meteo forecast models ---------------------------------------------
OPEN_METEO = "https://api.open-meteo.com/v1/forecast"
CUR_FIELDS = ("temperature_2m,precipitation,weather_code,wind_speed_10m,"
              "wind_direction_10m,wind_gusts_10m,cape,visibility")


def _pick(d, base):
    """d[base], tolerating model-suffixed keys (wind_speed_10m_ncep_hrrr_conus)."""
    if d.get(base) is not None:
        return d[base]
    for k, v in d.items():
        if k.startswith(base + "_") and v is not None:
            return v
    return None


def _forecast_params(model_id=None):
    p = {"latitude": SITE.lat, "longitude": SITE.lon, "current": CUR_FIELDS,
         "wind_speed_unit": "kn", "temperature_unit": "fahrenheit",
         "precipitation_unit": "inch", "timezone": SITE.timezone}
    if model_id:
        p["models"] = model_id
    return p


def parse_current(c: dict) -> dict:
    """Open-Meteo 'current' block -> plain values.

    Open-Meteo's current precipitation is the TOTAL over the preceding
    interval (15 min, given in seconds as `interval`), not an hourly rate.
    The rain limits are inches per HOUR, so convert. Before Nov 2026 this was
    compared raw, which made rain read about 4x lighter than it was.
    """
    vis = _pick(c, "visibility")
    precip = _pick(c, "precipitation")
    interval_s = c.get("interval") or 900
    return {
        "temp_f": _pick(c, "temperature_2m"),
        "precip_in_hr": None if precip is None else precip * 3600 / interval_s,
        "weather_code": _pick(c, "weather_code"),
        "wind": _pick(c, "wind_speed_10m"),
        "dir": _pick(c, "wind_direction_10m"),
        "gust": _pick(c, "wind_gusts_10m"),
        "cape": _pick(c, "cape"),
        "vis_mi": None if vis is None else vis / 1609.34,
    }


def fetch_forecast() -> dict:
    """Primary model plus cross-check. Never raises; 'primary' is None if
    every model failed."""
    runs, errors = {}, []
    for m in SITE.forecast_models:
        try:
            runs[m.name] = parse_current(http_json(OPEN_METEO, params=_forecast_params(m.open_meteo_id))
                                         .get("current") or {})
        except SourceError as e:
            errors.append(f"{m.name}: {e}")
            log(f"forecast model {m.name} failed: {e}")

    primary, source = None, None
    for m in SITE.forecast_models:                 # site file order = priority
        r = runs.get(m.name)
        if r and r["wind"] is not None:
            primary, source = r, m.label
            break
    if primary is None:
        try:
            r = parse_current(http_json(OPEN_METEO, params=_forecast_params()).get("current") or {})
            if r["wind"] is not None:
                primary, source = r, "global best-match (preferred models unavailable)"
        except SourceError as e:
            errors.append(f"best-match: {e}")

    winds = {n: round(r["wind"]) for n, r in runs.items() if r and r["wind"] is not None}
    return {"primary": primary, "source": source, "agreement": assess_agreement(winds),
            "errors": errors}


def assess_agreement(model_winds: dict) -> dict:
    if len(model_winds) < 2:
        return {"level": "SINGLE-SOURCE", "spread": None, "winds": model_winds}
    spread = max(model_winds.values()) - min(model_winds.values())
    level = "HIGH" if spread <= 3 else "MODERATE" if spread <= 6 else "LOW"
    return {"level": level, "spread": spread, "winds": model_winds}


def fetch_marine() -> dict:
    """Waves / water temp — display only, never decides a call."""
    try:
        m = http_json("https://marine-api.open-meteo.com/v1/marine",
                      params={"latitude": SITE.lat, "longitude": SITE.lon,
                              "current": "wave_height,sea_surface_temperature",
                              "timezone": SITE.timezone}).get("current") or {}
    except SourceError as e:
        log(f"marine fetch failed (display only): {e}")
        return {}
    wave, sst = m.get("wave_height"), m.get("sea_surface_temperature")
    return {"wave_ft": None if wave is None else wave * 3.281,
            "sst_f": None if sst is None else sst * 9 / 5 + 32}


# --- NWS alerts ----------------------------------------------------------------
def alert_names(features, ignore=None) -> set:
    """Event names from NWS alert features. Leaves out NWS tests and exercises
    (status other than Actual, the same rule the storm briefing uses) and any
    alert whose name contains a word on nws_routing.ignore in the site file:
    those are never shown anywhere and never count toward a call."""
    if ignore is None:
        ignore = (RAW_SITE.get("nws_routing") or {}).get("ignore") or []
    ignore = [str(w).lower() for w in ignore if str(w).strip()]
    out = set()
    for feat in features or []:
        p = (feat or {}).get("properties") or {}
        ev = p.get("event")
        if not ev or str(p.get("status") or "Actual") != "Actual":
            continue
        if any(w in ev.lower() for w in ignore):
            continue
        out.add(ev)
    return out


def fetch_nws() -> dict:
    """Active NWS alerts for the site's point AND its marine zone(s).

    Marine products (Small Craft Advisory, Gale Warning, Special Marine
    Warning) are issued for water zones, so a point query at a dock on land
    can miss them. The zone query makes sure they're seen. ok is False if
    ANY query failed — the alert says what couldn't be checked, and no
    all-clear goes out until every query answers.
    """
    queries = [("point", {"point": f"{SITE.lat},{SITE.lon}"})]
    queries += [(f"zone {z}", {"zone": z}) for z in SITE.nws_marine_zones]
    names, failed = set(), []
    for label, params in queries:
        try:
            data = http_json("https://api.weather.gov/alerts/active", params=params,
                             headers={"Accept": "application/geo+json"})
            names.update(alert_names(data.get("features", [])))
        except SourceError as e:
            failed.append(label)
            log(f"NWS {label} query failed: {e}")
    # ok only if EVERY query answered: a missing zone query means marine
    # warnings went unchecked, which must block any all-clear.
    return {"names": sorted(names), "ok": not failed, "failed": failed}


# --- Live observations ---------------------------------------------------------
MS_TO_KN = 1.94384


def _obs_weatherlink_embed(src) -> Observation:
    if fetch_sagamore is None:
        raise SourceError("sagamore.py not importable")
    try:
        s = fetch_sagamore(session=HTTP)
    except SagamoreUnavailable as e:
        raise SourceError(str(e))
    except Exception as e:
        raise SourceError(f"{type(e).__name__}: {e}")
    if not isinstance(s, dict) or s.get("wind_kn") is None:
        raise SourceError(f"unusable data: {s!r}"[:200])
    age = (time.time() - s["observed_epoch"]) / 60 if s.get("observed_epoch") else 0
    if age > src.max_age_min:
        raise SourceError(f"stale ({age:.0f} min old)")
    return Observation(wind_kn=s["wind_kn"], gust_kn=s.get("gust_kn"), dir_deg=s.get("wind_dir_deg"),
                       station=src.label, age_min=max(age, 0),
                       exposure_offset_kn=src.exposure_offset_kn,
                       gust_monitored=s.get("gust_monitored", s.get("gust_kn") is not None),
                       peak_gust_kn=s.get("peak_gust_kn"))


def _obs_ndbc(src) -> Observation:
    sid = src.params["station"]
    txt = http_get(f"https://www.ndbc.noaa.gov/data/realtime2/{sid}.txt").text
    rows = [l.split() for l in txt.splitlines() if l.strip() and not l.startswith("#")]
    if not rows or len(rows[0]) < 8:
        raise SourceError("no data rows")
    p = rows[0]                                    # newest first
    try:
        t = datetime(int(p[0]), int(p[1]), int(p[2]), int(p[3]), int(p[4]), tzinfo=timezone.utc)
    except ValueError:
        raise SourceError(f"bad timestamp {p[:5]}")
    age = (datetime.now(timezone.utc) - t).total_seconds() / 60
    if age > src.max_age_min:
        raise SourceError(f"stale ({age:.0f} min old)")

    def num(v):
        return None if v in ("MM", "") else float(v)

    wdir, wspd, gst = num(p[5]), num(p[6]), num(p[7])
    if wspd is None:
        raise SourceError("wind missing")
    return Observation(wind_kn=wspd * MS_TO_KN, gust_kn=None if gst is None else gst * MS_TO_KN,
                       dir_deg=wdir, station=src.label, age_min=max(age, 0),
                       exposure_offset_kn=src.exposure_offset_kn)


def _obs_tempest(src) -> Observation:
    if fetch_tempest is None:
        raise SourceError("tempest.py not importable")
    sid = src.params.get("station_id")
    if not sid:
        raise SourceError("no station_id set in the site file")
    try:
        t = fetch_tempest(sid, auth=src.params.get("auth", "public"), session=HTTP)
    except TempestUnavailable as e:
        raise SourceError(str(e))
    except Exception as e:
        raise SourceError(f"{type(e).__name__}: {e}")
    age = (time.time() - t["observed_epoch"]) / 60
    if age > src.max_age_min:
        raise SourceError(f"stale ({age:.0f} min old)")
    return Observation(wind_kn=t["wind_kn"], gust_kn=t["gust_kn"], dir_deg=t["wind_dir_deg"],
                       station=src.label, age_min=max(age, 0),
                       exposure_offset_kn=src.exposure_offset_kn,
                       gust_monitored=t["gust_monitored"], air_temp_f=t.get("air_temp_f"))


def _obs_wunderground(src) -> Observation:
    if fetch_wu is None:
        raise SourceError("wunderground.py not importable")
    sid = src.params.get("station")
    if not sid:
        raise SourceError("no station set in the site file")
    try:
        w = fetch_wu(sid, session=HTTP)
    except WUUnavailable as e:
        raise SourceError(str(e))
    except Exception as e:
        raise SourceError(type(e).__name__)      # no message: it could hold the request URL
    age = (time.time() - w["observed_epoch"]) / 60
    if age > src.max_age_min:
        raise SourceError(f"stale ({age:.0f} min old)")
    return Observation(wind_kn=w["wind_kn"], gust_kn=w["gust_kn"], dir_deg=w["wind_dir_deg"],
                       station=src.label, age_min=max(age, 0),
                       exposure_offset_kn=src.exposure_offset_kn,
                       gust_monitored=w["gust_monitored"], air_temp_f=w.get("air_temp_f"))


OBS_FETCHERS = {"weatherlink_embed": _obs_weatherlink_embed, "ndbc": _obs_ndbc,
                "tempest": _obs_tempest, "wunderground": _obs_wunderground}


# --- Lightning -----------------------------------------------------------------
def lightning_status(st: dict, now_epoch: float) -> tuple:
    """(Lightning or None, log line, gap note or None).

    Asks every station flagged "lightning": true for the closest strike in the
    hold window. A strike inside the halt radius is REMEMBERED in state.json,
    so the halt runs its full time even if the sensor then goes offline (storms
    knock out power and WiFi) or reports a later, more distant strike."""
    stop_mi, hold_min = SITE.shared.lightning_stop_mi, SITE.shared.lightning_hold_min
    if stop_mi is None:
        return None, None, None
    sensors = [s for s in SITE.observation_sources
               if s.type == "tempest" and s.params.get("lightning")]
    gap, line, checked = None, None, False
    if not sensors or fetch_lightning is None:
        gap = "No lightning sensor available — the lightning rule was NOT checked this run"
        sensors = []
    for src in sensors:
        try:
            r = fetch_lightning(src.params.get("station_id"), auth=src.params.get("auth", "token"),
                                device_id=src.params.get("device_id"), window_min=hold_min,
                                session=HTTP, now=now_epoch)
        except Exception as e:
            why = str(e) if isinstance(e, TempestUnavailable) else type(e).__name__
            gap = f"Lightning sensor at {src.label} not checked this run ({why})"
            log(f"lightning {src.label} unavailable: {why}")
            continue
        checked, gap = True, None
        if r["closest_mi"] is None:
            line = f"Lightning: none detected in the last {hold_min:g} min ({src.label})"
        else:
            ago = (now_epoch - r["closest_epoch"]) / 60
            line = (f"Lightning: closest strike {r['closest_mi']:.1f} mi, {ago:.0f} min ago "
                    f"({src.label}); halt radius {stop_mi:g} mi")
            if r["closest_mi"] <= stop_mi:
                mem = st.get("lightning") or {}
                if r["closest_epoch"] >= mem.get("epoch", 0):
                    st["lightning"] = {"epoch": r["closest_epoch"], "mi": round(r["closest_mi"], 2),
                                       "station": src.label}
        break

    mem = st.get("lightning")
    if mem and now_epoch - mem["epoch"] <= hold_min * 60:
        return (Lightning(distance_mi=mem["mi"], minutes_ago=max(0, (now_epoch - mem["epoch"]) / 60),
                          station=mem["station"], sensor_offline=not checked), line, gap)
    st["lightning"] = None
    return None, line, gap


# A station counts as a main one (worth flagging when it is missing, and used
# for the stations-disagree check) at this weight or more.
MAIN_STATION_WEIGHT = 0.5
# Main stations further apart than this, in knots of sustained wind, get a note.
STATION_SPREAD_NOTE_KN = 8


def station_weight(src) -> float:
    """The station's "weight" from the site file; 1 if it has none."""
    try:
        w = float(src.params.get("weight", 1.0))
    except (TypeError, ValueError):
        w = 1.0
    return max(0.0, w)


def harbor_kn(v, obs):
    """A station's reading in harbor terms: an exposed station (a buoy) reads
    windier than the launch, so its offset comes off first."""
    return None if v is None else max(0.0, v - (obs.exposure_offset_kn or 0))


def fetch_stations() -> tuple:
    """Ask every switched-on station.

    Returns ([(source, Observation), ...] for the ones with a fresh reading,
             [(label, why, weight, id), ...] for the ones without).
    A source with "backup_for" is a second route to a station already on the
    list (Sagamore through WeatherLink); it is asked only when that station
    did not answer, so one station is never counted twice."""
    readings, skipped, answered = [], [], set()
    for src in SITE.observation_sources:
        primary = src.params.get("backup_for")
        if primary and primary in answered:
            continue
        fn = OBS_FETCHERS.get(src.type)
        try:
            if fn is None:
                raise SourceError(f"unsupported source type '{src.type}'")
            o = fn(src)
            if src.params.get("ignore_direction"):
                # A station that swings (the race dock is on a mooring) reads true
                # wind speed but a meaningless direction. Use its speed only.
                o.dir_deg = None
            readings.append((src, o))
            answered.add(src.id)
        except (SourceError, KeyError, ValueError) as e:
            skipped.append((src.label, str(e), station_weight(src), src.id))
            log(f"obs {src.label} unavailable: {e}")
    return readings, skipped


def blend_observations(readings: list) -> Optional[Observation]:
    """One reading from every station that answered, by weight. No network.

    Sustained wind and direction: weighted averages. Gust: the weighted
    average, but never below the strongest gust at a "harbor" station.
    One station alone is passed through untouched."""
    use = [(src, o, station_weight(src)) for src, o in readings]
    use = [(src, o, w) for src, o, w in use if w > 0]
    if not use:
        return None
    if len(use) == 1:
        return use[0][1]
    total = sum(w for _, _, w in use)
    wind = sum(w * harbor_kn(o.wind_kn, o) for _, o, w in use) / total
    gusts = [(harbor_kn(o.gust_kn, o), w, src) for src, o, w in use if o.gust_kn is not None]
    gust = None
    if gusts:
        gust = sum(g * w for g, w, _ in gusts) / sum(w for _, w, _ in gusts)
        in_harbor = [g for g, _, src in gusts if src.params.get("harbor")]
        if in_harbor:
            gust = max(gust, max(in_harbor))
    dirs = [(o.dir_deg, w) for _, o, w in use if o.dir_deg is not None]
    x = sum(w * math.sin(math.radians(d)) for d, w in dirs)
    y = sum(w * math.cos(math.radians(d)) for d, w in dirs)
    direction = None if not dirs or (abs(x) < 1e-9 and abs(y) < 1e-9) else math.degrees(math.atan2(x, y)) % 360
    lead = max(use, key=lambda u: u[2])[1]          # the heaviest station sets the "how old" figure
    return Observation(wind_kn=wind, gust_kn=gust, dir_deg=direction,
                       station=f"{len(use)} stations, weighted", age_min=lead.age_min,
                       exposure_offset_kn=0, gust_monitored=bool(gusts))


def fetch_observation() -> tuple:
    """(blended Observation or None, the stations that did not answer,
    the individual readings)."""
    readings, skipped = fetch_stations()
    obs = blend_observations(readings)
    if obs is not None and len(readings) > 1:
        log("blend of " + ", ".join(f"{src.label} x{station_weight(src):g}" for src, _ in readings))
    return obs, skipped, readings


def spread_note(readings: list) -> Optional[str]:
    """A plain warning when the main stations disagree badly, e.g. the dock
    station reading calm (indoors, iced, blocked) while Sagamore reads a blow."""
    main = [(src, harbor_kn(o.wind_kn, o)) for src, o in readings
            if station_weight(src) >= MAIN_STATION_WEIGHT]
    if len(main) < 2:
        return None
    lo, hi = min(main, key=lambda m: m[1]), max(main, key=lambda m: m[1])
    if hi[1] - lo[1] < STATION_SPREAD_NOTE_KN:
        return None
    return (f"Stations disagree: {lo[0].label} reads {kn(lo[1])} kn, {hi[0].label} reads {kn(hi[1])} kn. "
            f"Check that the low one is working and in clear air.")


def station_rows(readings: list, skipped: list) -> list:
    """Every station as data, for the status card: what it read, or why not."""
    r1 = lambda v: None if v is None else round(v, 1)
    rows = []
    for src, o in readings:
        rows.append({"id": src.id, "label": src.label, "ok": True, "weight": station_weight(src),
                     "harbor": bool(src.params.get("harbor")), "wind_kn": r1(o.wind_kn),
                     "gust_kn": r1(o.gust_kn), "dir_deg": None if o.dir_deg is None else round(o.dir_deg),
                     "dir_compass": compass(o.dir_deg), "age_min": round(o.age_min),
                     "exposure_offset_kn": o.exposure_offset_kn or 0,
                     "air_temp_f": r1(o.air_temp_f)})
    for label, why, w, sid in skipped:
        rows.append({"id": sid, "label": label, "ok": False, "weight": w, "why": str(why)[:160]})
    return rows


def reading_lines(readings: list, skipped: list) -> list:
    """One plain line per station, with its weight, for the foot of an alert."""
    out = []
    for src, o in readings:
        gust = f" g{round(o.gust_kn)}" if o.gust_kn is not None else " (no gust reading)"
        heading = "(direction not used)" if src.params.get("ignore_direction") else compass(o.dir_deg)
        line = (f"  {src.label}: {kn(o.wind_kn)} kn{gust} {heading} "
                f"({round(o.age_min)} min ago), weight {station_weight(src):g}")
        if o.exposure_offset_kn:
            line += f", counted {o.exposure_offset_kn:g} kn lower (exposed)"
        out.append(line)
    for label, why, w, _ in skipped:
        out.append(f"  {label}: not available ({why}), weight {w:g}")
    return out


# ============================================================================
# Text formatting (every value may be missing)
# ============================================================================
COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
           "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]


def compass(d):
    return "—" if d is None else COMPASS[round((d % 360) / 22.5) % 16]


def kn(v):
    return "—" if v is None else f"{round(v)}"


def wx_text(c):
    if c in (95, 96, 99): return "Thunderstorm"
    if c in (80, 81, 82): return "Rain showers"
    if c in (61, 63, 65): return "Rain"
    if c in (51, 53, 55, 56, 57): return "Drizzle"
    if c in (45, 48): return "Fog"
    if c == 0: return "Clear"
    if c in (1, 2): return "Partly cloudy"
    if c == 3: return "Overcast"
    return "—"


def conditions_line(fc, marine):
    if not fc:
        return "Forecast unavailable"
    rain = "—" if fc["precip_in_hr"] is None else f"{fc['precip_in_hr']:.2f} in/hr"
    s = (f"Wind {kn(fc['wind'])} kn {compass(fc['dir'])}, gusts {kn(fc['gust'])} kn, "
         f"{wx_text(fc['weather_code'])}, rain {rain}")
    if marine.get("wave_ft") is not None:
        s += f", waves {marine['wave_ft']:.1f} ft"
    return s


def obs_line(obs):
    if obs is None:
        return "Observed: unavailable (no station reporting)"
    if obs.gust_kn is not None:
        g = f" g{round(obs.gust_kn)}"
    elif not obs.gust_monitored:
        g = " (gust not reported by station"
        g += f"; peak today {round(obs.peak_gust_kn)} kn)" if obs.peak_gust_kn is not None else ")"
    else:
        g = ""
    return (f"Observed at {obs.station}: {kn(obs.wind_kn)} kn{g} {compass(obs.dir_deg)} "
            f"({round(obs.age_min)} min ago)")


def dock_short(obs, fc) -> str:
    """The wind right now in a few words, for the foot of an email."""
    if obs is not None:
        gust = f", gusts {round(obs.gust_kn)}" if obs.gust_kn is not None else ""
        d = f", {compass(obs.dir_deg)}" if obs.dir_deg is not None else ""
        return f"Dock now: {kn(obs.wind_kn)} kn{gust}{d}"
    if fc:
        return (f"No station reporting. Forecast now: {kn(fc['wind'])} kn, gusts {kn(fc['gust'])}, "
                f"{compass(fc['dir'])}")
    return "No station or forecast reading"


def stations_short(readings: list) -> str:
    """Every station that answered, on one line: 'WFC race dock 5 g10, Sagamore YC 6 g11 WNW'."""
    bits = []
    for src, o in readings:
        gust = f" g{round(o.gust_kn)}" if o.gust_kn is not None else ""
        d = "" if src.params.get("ignore_direction") or o.dir_deg is None else f" {compass(o.dir_deg)}"
        bits.append(f"{src.label.split(' (')[0]} {kn(o.wind_kn)}{gust}{d}")
    return "Stations (kn): " + ", ".join(bits) if bits else ""


def short_reason(text: str) -> str:
    """A reason as an email shows it: the fact, without the explanation.
    'Gusts 18 kn — MEASURED at 3 stations, weighted' -> 'Gusts 18 kn (measured)'."""
    measured = " — MEASURED" in text
    head = text.split(" — MEASURED")[0]
    if head.startswith("Lightning"):
        m = re.search(r"Holds (\d+) more min", head)
        return head.split(" — ")[0] + (f". Holds {m.group(1)} more min." if m else ".")
    return head.split(" — ")[0] + (" (measured)" if measured else "")


def agreement_line(ag):
    if ag["level"] == "SINGLE-SOURCE":
        return "Model confidence: single-source (cross-check unavailable)"
    parts = ", ".join(f"{n} {w}" for n, w in ag["winds"].items())
    return f"Model agreement: {ag['level']} (spread {ag['spread']} kn — {parts})"


def data_gap_notes(fc, obs, skipped, nws) -> list:
    """Plain-language list of anything missing, so a quiet email never reads
    as 'checked and fine' when it wasn't checked."""
    notes = []
    if fc["primary"] is None:
        notes.append("Forecast models unavailable — storm, rain, visibility and instability "
                     "were NOT checked this run")
    if obs is None:
        notes.append("No live station reporting — call is forecast-only")
    else:
        # Only a main station going missing is worth a flag; a quiet buoy is not.
        missing = [f"{label} ({why})" for label, why, w, _ in skipped if w >= MAIN_STATION_WEIGHT]
        if missing:
            notes.append("Not in the wind reading this run: " + "; ".join(missing))
    if not nws["ok"]:
        notes.append(f"NWS alerts could not be checked this run ({', '.join(nws['failed'])})")
    return notes


# ============================================================================
# Sending
# ============================================================================
def _recipients(var):
    return [x.strip() for x in os.environ.get(var, "").split(",") if x.strip()]


# Off season (Jonathan, Dec 30 2026): "recipients": {"manager_only": true} in the
# site file sends every email to the manager list (the MANAGER_TO secret) and to
# nobody else. The staff and briefing lists stay in their secrets, untouched,
# and are used again as soon as the switch is turned off. Texts are not affected.
MANAGER_ONLY = (RAW_SITE.get("recipients") or {}).get("manager_only") is True


def email_recipients() -> list:
    """Who an email goes to: the list in EMAIL_TO, or only the manager list
    while the manager_only switch is on. With the switch on and no MANAGER_TO
    in this step, nobody: the staff list is paused, so it is not a fallback."""
    if not MANAGER_ONLY:
        return _recipients("EMAIL_TO")
    to = _recipients("MANAGER_TO")
    if not to:
        log("!!! recipients.manager_only is on but MANAGER_TO is not set in this step. "
            "Email not sent: the staff list is paused.")
    return to


def send_sms(body):
    """True sent, False failed, None not configured."""
    sid, token, frm = (os.environ.get(k) for k in ("TWILIO_SID", "TWILIO_TOKEN", "TWILIO_FROM"))
    to = _recipients("ALERT_SMS_TO")
    if not (sid and token and frm and to):
        return None
    try:
        from twilio.rest import Client
        client = Client(sid, token)
    except Exception as e:
        log(f"SMS setup failed: {e}")
        return False
    ok = 0
    for num in to:
        try:
            client.messages.create(body=body[:1500], from_=frm, to=num)
            ok += 1
        except Exception as e:
            log(f"SMS to {num} failed: {e}")
    log(f"SMS sent to {ok} of {len(to)} number(s)")
    # Any number reached counts as delivered, so a retry never re-texts the
    # people who already got it.
    return ok > 0


DEFAULT_FROM_NAME = "WFC Weather Monitor Alert System"
EMAIL_IMAGE_BRANCH = "email-images"          # branch that holds the pictures emails link to
IMG_TAG = re.compile(r'<img src="cid:conditions"[^>]*>')


def host_image(png: bytes) -> Optional[str]:
    """Put an email's picture online and return its web address, or None.

    The mail relay (Brevo) drops pictures that travel inside an email, so an
    inline picture shows as an empty box. The picture is saved to the
    EMAIL_IMAGE_BRANCH branch of this repository instead and the email links
    to it. Needs GITHUB_TOKEN (contents: write) in the step's environment.
    Never raises: with no address the email simply goes without a picture."""
    token = os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not (png and token and repo):
        log("Email picture not hosted: no GITHUB_TOKEN in this step.")
        return None
    try:
        import base64
        import secrets
        now = datetime.now(timezone.utc)
        path = f"{now:%Y/%m}/{now:%d-%H%M%S}-{secrets.token_hex(4)}.png"
        r = requests.put(
            f"https://api.github.com/repos/{repo}/contents/{path}",
            headers={"Authorization": f"Bearer {token}",
                     "Accept": "application/vnd.github+json"},
            json={"message": "email picture [skip ci]", "branch": EMAIL_IMAGE_BRANCH,
                  "content": base64.b64encode(png).decode("ascii")},
            timeout=20)
        if r.status_code not in (200, 201):
            log(f"Email picture not hosted: GitHub answered {r.status_code}.")
            return None
        log(f"Email picture hosted: {path}")
        return f"https://raw.githubusercontent.com/{repo}/{EMAIL_IMAGE_BRANCH}/{path}"
    except Exception as e:
        log(f"Email picture not hosted: {type(e).__name__}.")
        return None


def place_image(html_body: str, url: Optional[str]) -> str:
    """Point the email's picture at its web address, or take the picture out
    when there is none, so nobody sees an empty box."""
    if url:
        return html_body.replace('"cid:conditions"', f'"{url}"')
    return IMG_TAG.sub("", html_body)


def send_email(subject, text_body, html_body=None, image_png=None):
    """True sent, False failed after retry, None not configured."""
    host, user, pw = (os.environ.get(k) for k in ("SMTP_HOST", "SMTP_USER", "SMTP_PASS"))
    try:
        port = int(os.environ.get("SMTP_PORT") or 587)
    except ValueError:
        log(f"SMTP_PORT secret is not a number ({os.environ.get('SMTP_PORT')!r}); using 587")
        port = 587
    # EMAIL_FROM may be a bare address or "Name <address>". EMAIL_FROM_NAME,
    # if set, is the display name inboxes show. The bare address is what the
    # mail server sends from, so it must be a sender verified in Brevo.
    name_in_from, frm = parseaddr(os.environ.get("EMAIL_FROM") or user)
    frm = frm or user
    display = (os.environ.get("EMAIL_FROM_NAME") or name_in_from or DEFAULT_FROM_NAME).strip()
    reply_to = (os.environ.get("EMAIL_REPLY_TO") or "").strip()
    to = email_recipients()
    if not (host and user and pw and to):
        log("Email not configured, skipping.")
        return None
    log(f"Email going to {len(to)} address(es)" + (": the manager list only (staff list paused)." if MANAGER_ONLY else "."))

    if html_body:
        html_body = place_image(html_body, host_image(image_png) if image_png else None)
        msg = MIMEMultipart("alternative")
        msg.attach(MIMEText(text_body, "plain", "utf-8"))
        msg.attach(MIMEText(html_body, "html", "utf-8"))
    else:
        msg = MIMEText(text_body, "plain", "utf-8")
    msg["Subject"], msg["To"] = subject, ", ".join(to)
    msg["From"] = formataddr((display, frm))
    if reply_to:
        msg["Reply-To"] = reply_to

    for attempt in range(1, SEND_ATTEMPTS + 1):
        try:
            if port == 465:
                server = smtplib.SMTP_SSL(host, port, timeout=30)
            else:
                server = smtplib.SMTP(host, port, timeout=30)
                server.starttls()
            with server:
                server.login(user, pw)
                server.sendmail(frm, to, msg.as_string())
            log(f"Email sent: {subject}")
            return True
        except Exception as e:
            log(f"Email attempt {attempt} failed: {e}")
            if attempt < SEND_ATTEMPTS:
                time.sleep(RETRY_DELAY_S)
    return False


def deliver(subject, sms_body, text_body, html_body=None, image_png=None):
    """Send on every configured channel. True if ANY channel delivered,
    False if channels are configured but all failed, None if none configured."""
    if DRY_RUN:
        log(f"[DRY RUN] would send: {subject}\n{text_body}\n[DRY RUN] end of message")
        return True
    results = [send_sms(sms_body), send_email(subject, text_body, html_body, image_png)]
    if any(r is True for r in results):
        return True
    if any(r is False for r in results):
        return False
    log("!!! No alert channel configured — nothing was sent.")
    return None


LEVEL_HTML = {"GO": "#2fa36b", "CAUTION": "#b87400", "STOP": "#c62828"}


def esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def fleet_table_html(rows):
    """Fleet status as a real table — readable even when images are blocked."""
    out = ['<table cellpadding="0" cellspacing="0" border="0" style="border-collapse:collapse;'
           'width:100%;max-width:460px;font-family:Arial,Helvetica,sans-serif;font-size:14px;'
           'margin:8px 0 4px"><tr>'
           '<th align="left" style="padding:6px 8px;border-bottom:2px solid #ccc;font-size:11px;'
           'letter-spacing:.08em;color:#666">FLEET</th>'
           '<th align="right" style="padding:6px 8px;border-bottom:2px solid #ccc;font-size:11px;'
           'letter-spacing:.08em;color:#666">STATUS</th></tr>']
    for label, lvl, why in rows:
        color = LEVEL_HTML[lvl]
        note = f'<span style="color:#777;font-size:12px"> — {esc(why)}</span>' if why else ""
        out.append(f'<tr><td style="padding:7px 8px;border-bottom:1px solid #eee">'
                   f'<span style="display:inline-block;width:4px;height:13px;background:{color};'
                   f'vertical-align:-2px;margin-right:8px"></span>{esc(label)}{note}</td>'
                   f'<td align="right" style="padding:7px 8px;border-bottom:1px solid #eee;'
                   f'color:{color};font-weight:bold">{LEVEL_WORD[lvl]}</td></tr>')
    out.append("</table>")
    return "".join(out)


def fleet_table_text(rows):
    return "\n".join(f"  {label:<16} {LEVEL_WORD[lvl]}" + (f"  ({why})" if why else "")
                     for label, lvl, why in rows)


DISCLAIMER = "This assists the call; it does not make it. Confirm lightning by eye and ear (30-30 rule)."


OUTLOOK_TITLE = "Next few hours"


def build_message(lead, reasons, ctx, has_image, reasons_title="Reasons"):
    """(text_body, html_body) for an alert or all-clear. Kept short on
    purpose: the lead, the reasons, the picture, the fleet, the next few
    hours, and one or two lines of readings. Model names, model agreement and
    station weights are in the run log, not the email."""
    reasons = [short_reason(r) for r in reasons]
    details = [ctx.get("dock_short") or ctx["obs_line"]]
    if ctx.get("stations_short"):
        details.append(ctx["stations_short"])
    if ctx["nws_names"]:
        details.append(f"NWS: {', '.join(ctx['nws_names'])}")
    if ctx.get("lightning_line"):
        details.append(ctx["lightning_line"])

    text = lead
    if reasons:
        text += f"\n\n{reasons_title}:\n" + "\n".join(f"  • {r}" for r in reasons)
    if ctx["fleet_rows"]:
        text += "\n\nFleet:\n" + fleet_table_text(ctx["fleet_rows"])
    outlook_rows = ctx.get("outlook_lines") or []
    if outlook_rows:
        text += f"\n\n{OUTLOOK_TITLE}:\n" + "\n".join(f"  • {r}" for r in outlook_rows)
    if ctx["gaps"]:
        text += "\n\nData gaps:\n" + "\n".join(f"  ! {g}" for g in ctx["gaps"])
    text += "\n\n" + "\n".join(details) + "\n\n" + DISCLAIMER

    h = ['<div style="font-family:Arial,Helvetica,sans-serif;font-size:15px;color:#222;'
         'line-height:1.5;max-width:620px">', f'<p style="margin:0 0 10px;font-size:17px"><b>{esc(lead)}</b></p>']
    if reasons:
        h.append('<ul style="margin:0 0 12px;padding-left:20px">' +
                 "".join(f"<li>{esc(r)}</li>" for r in reasons) + "</ul>")
    if has_image:
        h.append('<img src="cid:conditions" width="720" alt="Wind compass and fleet status" '
                 'style="width:100%;max-width:720px;height:auto;border:1px solid #ddd;'
                 'border-radius:6px;margin:6px 0 2px">')
    if ctx["fleet_rows"]:
        h.append(fleet_table_html(ctx["fleet_rows"]))
    if outlook_rows:
        h.append('<div style="margin:12px 0 4px;padding:8px 12px;background:#eef4fb;'
                 'border-left:4px solid #2b6cb0;font-size:14px">'
                 f'<b>{esc(OUTLOOK_TITLE)}</b>'
                 '<ul style="margin:6px 0 2px;padding-left:18px">' +
                 "".join(f"<li>{esc(r)}</li>" for r in outlook_rows) + "</ul></div>")
    if ctx["gaps"]:
        h.append('<p style="margin:12px 0 4px;padding:8px 10px;background:#fff4e5;'
                 'border-left:4px solid #b87400;font-size:13px"><b>Data gaps:</b><br>' +
                 "<br>".join(esc(g) for g in ctx["gaps"]) + "</p>")
    h.append('<p style="margin:14px 0 4px;font-size:13px;color:#555">' +
             "<br>".join(esc(d) for d in details) + "</p>")
    h.append('<p style="margin:12px 0 0;font-size:12px;color:#777;border-top:1px solid #eee;'
             f'padding-top:8px">{esc(DISCLAIMER)}</p></div>')
    return text, "".join(h)


# ============================================================================
# State
# ============================================================================
def blank_state():
    # "briefing" belongs to briefing.py (the storm briefing); it is carried
    # through untouched so the two programs can share one state file.
    return {"version": STATE_VERSION, "lightning": None, "briefing": {}, "headsup": {},
            "headsup_on": False,
            "activities": {a.id: {"level": "GO", "below_runs": 0, "below_peak": "GO"}
                           for a in SITE.activities},
            "health": {"forecast": 0, "observation": 0, "nws": 0, "degraded_notified": False}}


def _count(v) -> int:
    """A non-negative whole number from state.json, or 0 if it's anything else."""
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0


def load_state():
    """Read state.json, upgrading the original {"paddle": "GO", ...} format.
    A missing or corrupt file starts from all-GO rather than crashing."""
    st = blank_state()
    try:
        raw = json.loads(STATE_FILE.read_text())
    except FileNotFoundError:
        return st
    except Exception as e:
        log(f"state.json unreadable ({e}); starting fresh")
        return st
    if not isinstance(raw, dict):
        return st
    if "activities" in raw:                                   # v2
        acts = raw.get("activities")
        for aid, rec in (acts.items() if isinstance(acts, dict) else ()):
            if aid in st["activities"] and isinstance(rec, dict) and rec.get("level") in ORDER:
                st["activities"][aid] = {
                    "level": rec["level"],
                    "below_runs": _count(rec.get("below_runs")),
                    "below_peak": rec["below_peak"] if rec.get("below_peak") in ORDER else "GO"}
        if isinstance(raw.get("briefing"), dict):
            st["briefing"] = raw["briefing"]
        st["headsup_on"] = raw.get("headsup_on") is True
        hu = raw.get("headsup")
        for aid, when in (hu.items() if isinstance(hu, dict) else ()):
            if aid in st["activities"] and isinstance(when, (int, float)) and not isinstance(when, bool):
                st["headsup"][aid] = float(when)
        lt = raw.get("lightning")
        if (isinstance(lt, dict) and isinstance(lt.get("station"), str)
                and all(isinstance(lt.get(k), (int, float)) and not isinstance(lt.get(k), bool)
                        for k in ("epoch", "mi"))):
            st["lightning"] = {"epoch": float(lt["epoch"]), "mi": float(lt["mi"]),
                               "station": lt["station"]}
        health = raw.get("health")
        for k, v in (health.items() if isinstance(health, dict) else ()):
            if k == "degraded_notified":
                st["health"][k] = v is True
            elif k in st["health"]:
                st["health"][k] = _count(v)
    else:                                                     # v1: {"paddle": "GO"}
        for aid, lvl in raw.items():
            if aid in st["activities"] and lvl in ORDER:
                st["activities"][aid]["level"] = lvl
    return st


def save_state(st):
    """Write atomically so a cancelled run can't leave half a file."""
    if DRY_RUN:
        log("[DRY RUN] state.json not changed")
        return
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=2) + "\n")
    os.replace(tmp, STATE_FILE)


# ============================================================================
# Health: tell a human when the monitor itself can't be trusted
# ============================================================================
HEALTH_PARTS = {"forecast": "forecast models", "observation": "every live station",
                "nws": "NWS alerts"}


def update_health(st, ok: dict, ts: str):
    h = st["health"]
    for part, good in ok.items():
        h[part] = 0 if good else h.get(part, 0) + 1
    n = SITE.health_alert_after_runs
    down = [HEALTH_PARTS[p] for p in HEALTH_PARTS if h.get(p, 0) >= n]
    tag = SITE.short_name
    if down and not h["degraded_notified"]:
        what = ", ".join(down)
        body = (f"The {tag} weather monitor has been unable to reach {what} for {n}+ "
                f"consecutive runs (as of {ts}).\n\nAlerts are still running on whatever data "
                f"remains, but treat the monitor as unreliable until you get the all-clear "
                f"email. Make the call by eye.")
        if deliver(f"⚠️ {tag} monitor degraded — {what} down",
                   f"⚠️ {tag} monitor degraded: {what} down. Make the call by eye. ({ts})",
                   body):
            h["degraded_notified"] = True
    elif not down and h["degraded_notified"]:
        if deliver(f"✅ {tag} monitor back to normal",
                   f"✅ {tag} monitor back to normal ({ts})",
                   f"All weather data sources are reporting again as of {ts}."):
            h["degraded_notified"] = False
    return down


def ping_healthcheck(fail: bool, summary: str):
    """Dead-man's switch: ping HEALTHCHECK_URL (e.g. healthchecks.io) every run.
    If the pings stop — cron-job.org down, token expired, Actions broken —
    the service emails you. Never lets a ping problem break the run."""
    url = os.environ.get("HEALTHCHECK_URL")
    if not url or DRY_RUN:
        return
    try:
        HTTP.post(url.rstrip("/") + ("/fail" if fail else ""), data=summary[:9000].encode(),
                  timeout=10)
    except Exception as e:
        log(f"healthcheck ping failed (ignored): {e}")


# ============================================================================
# Main
# ============================================================================
# --- Trend outlook ----------------------------------------------------------
# Extra lines for the emails: which way the wind and pressure are heading and
# what the next few hours look like against the HALT lines. Advisory only.
# Nothing here feeds a call, and any failure just leaves the lines out.
HOURLY_FIELDS = "wind_speed_10m,wind_gusts_10m,wind_direction_10m"
OUTLOOK_MIN_BUDGET_S = 45       # skip the outlook rather than squeeze the real checks
WIND_CODES = ("wind", "gust", "offshore_wind",
              "forecast_wind", "forecast_gust", "forecast_offshore_wind")
SAFE_ERRORS = ("SourceError", "TempestUnavailable", "WUUnavailable")   # messages written by us, no URLs


def _station_history(src) -> list:
    """Recent readings for one station, or raises. Only station types that
    keep a history are supported."""
    if src.type == "tempest":
        from tempest import fetch_history
        if not src.params.get("device_id"):
            raise SourceError("no device_id in the site file")
        return fetch_history(src.params["device_id"], auth=src.params.get("auth", "token"), session=HTTP)
    if src.type == "wunderground":
        from wunderground import fetch_history
        return fetch_history(src.params.get("station"), session=HTTP)
    raise SourceError(f"{src.type} stations keep no history the outlook can read")


def fetch_hourly(fc: dict, now, hours: int = 6) -> Optional[list]:
    """The primary model's next `hours` whole hours as
    [{"when", "wind", "gust", "dir"}, ...], or None when it could not be
    read. Never raises."""
    model = next((m for m in SITE.forecast_models if m.label == fc.get("source")), None)
    if model is None or not fc.get("primary"):
        return None
    try:
        params = {"latitude": SITE.lat, "longitude": SITE.lon, "hourly": HOURLY_FIELDS,
                  "wind_speed_unit": "kn", "timezone": SITE.timezone, "forecast_days": 2,
                  "models": model.open_meteo_id}
        return parse_hourly(http_json(OPEN_METEO, params=params), now, hours)
    except Exception as e:
        why = str(e) if isinstance(e, SourceError) else type(e).__name__
        log(f"hourly forecast not read ({why})")
        return None


def closing_time(now) -> Optional[datetime]:
    """Today's closing time while open, else None."""
    if not in_operating_hours(SITE, now.hour):
        return None
    return now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=SITE.close_hour)


def forecast_ahead(fc: dict, obs, now) -> tuple:
    """The forecast rule's input: (AheadPoints or None, hourly list or None).

    None for the points means the rule is off or the hourly forecast could
    not be read, and the calls are then made exactly as they were before the
    rule existed. Never raises."""
    if not SITE.forecast_rule.enabled:
        return None, None
    try:
        hourly = fetch_hourly(fc, now)
        if hourly is None:
            log("FORECAST RULE: no hourly forecast this run; the model's wind for right now is judged instead")
            return None, []               # [] = already tried, so the outlook does not fetch it again
        try:
            cap = float((RAW_SITE.get("outlook") or {}).get("bias_max_kn", 8))
        except (TypeError, ValueError):
            cap = 8.0
        p = fc["primary"]
        pts, bw, bg = ahead_from_hourly(
            hourly, now, SITE.forecast_rule.close_ahead_min,
            obs_wind=None if obs is None else obs.wind_kn, obs_gust=None if obs is None else obs.gust_kn,
            model_wind=p.get("wind"), model_gust=p.get("gust"), cap=cap, close_at=closing_time(now))
        if pts is None:
            log("FORECAST RULE: the hourly forecast does not cover the next hour; "
                "the model's wind for right now is judged instead")
            return None, hourly
        if pts:
            peak_w = max((q.wind_kn for q in pts if q.wind_kn is not None), default=None)
            peak_g = max((q.gust_kn for q in pts if q.gust_kn is not None), default=None)
            log(f"FORECAST RULE: next {SITE.forecast_rule.close_ahead_min:g} min to {pts[-1].label}: "
                f"wind up to {kn(peak_w)} kn, gusts up to {kn(peak_g)} kn "
                f"({fc['source']} hourly, shifted {bw:+.0f} kn sustained and {bg:+.0f} kn gusts to match the stations)")
        return pts, hourly
    except Exception as e:
        log(f"FORECAST RULE failed (ignored; the model's wind for right now is judged instead): {type(e).__name__}")
        return None, None


def outlook_lines(st: dict, fc: dict, obs, snap: dict, now, hourly: Optional[list] = None) -> list:
    """The trend outlook as plain lines. Never raises; [] when switched off
    or when nothing could be worked out. hourly: the primary model's hours if
    gather() already read them, so they are not fetched twice."""
    if outlook is None:
        return []
    try:
        cfg = outlook.settings(RAW_SITE)
        if not cfg.get("enabled"):
            return []
        if budget_left() < OUTLOOK_MIN_BUDGET_S:
            log("outlook skipped: this run is short on time")
            return []
        now_epoch = now.timestamp()
        by_id = {s.id: s for s in SITE.observation_sources}
        short = lambda src: src.label.split(" (")[0]      # "WFC race dock (Tempest)" -> "WFC race dock"
        history = {}
        for sid in dict.fromkeys(list(cfg["wind_stations"]) + list(cfg["pressure_stations"])):
            src = by_id.get(sid)
            if src is None:
                continue
            try:
                history[sid] = _station_history(src)
                if src.params.get("ignore_direction"):
                    history[sid] = [dict(r, dir=None) for r in history[sid]]
            except Exception as e:
                # type name only for unexpected errors: the text could hold a URL with a key in it
                why = str(e) if type(e).__name__ in SAFE_ERRORS else type(e).__name__
                log(f"outlook: no history from {src.label} ({why})")

        wind = outlook.wind_trend([(short(by_id[sid]), station_weight(by_id[sid]), history[sid])
                                   for sid in cfg["wind_stations"] if sid in history], now_epoch, cfg)
        pressure, pressure_station = None, None
        for sid in cfg["pressure_stations"]:
            if sid in history:
                pressure = outlook.pressure_trend(history[sid], now_epoch, cfg)
                if pressure is not None:
                    pressure_station = short(by_id[sid])
                    break

        forecast_lines, basis = [], None
        model = next((m for m in SITE.forecast_models if m.label == fc.get("source")), None)
        if model is not None and fc.get("primary"):
            try:
                close_at = closing_time(now)                 # during the day, stop at closing time
                if hourly is not None:
                    hours = [h for h in hourly if h["when"] <= now + timedelta(hours=int(cfg["hours"]))
                             and (close_at is None or h["when"] <= close_at)]
                else:
                    params = {"latitude": SITE.lat, "longitude": SITE.lon, "hourly": HOURLY_FIELDS,
                              "wind_speed_unit": "kn", "timezone": SITE.timezone, "forecast_days": 2,
                              "models": model.open_meteo_id}
                    hours = outlook.parse_hourly(http_json(OPEN_METEO, params=params), now, int(cfg["hours"]), close_at)
                acts = []
                for a in snap["activities"]:
                    stored = (st.get("activities") or {}).get(a["id"], {}).get("level")
                    acts.append({"label": a["label"], "unit": a["id"],
                                 "halted": a["level"] == "STOP" or stored == "STOP",
                                 "wind_halt_now": any(f["level"] == "STOP" and f["code"] in WIND_CODES
                                                      for f in a["findings"])})

                def level_for(unit, w, g, d):
                    return wind_findings(SITE.activity(unit).limits, w, g, d, SITE).level
                forecast_lines, basis = outlook.forecast_part(
                    hours=hours, obs_wind=None if obs is None else obs.wind_kn,
                    obs_gust=None if obs is None else obs.gust_kn,
                    model_wind=fc["primary"].get("wind"), model_gust=fc["primary"].get("gust"),
                    model_label=model.name, activities=acts, level_for=level_for, cfg=cfg)
            except Exception as e:
                why = str(e) if isinstance(e, SourceError) else type(e).__name__
                log(f"outlook: no hourly forecast ({why})")

        if basis:
            log(f"outlook basis: {basis}")
        return outlook.build_lines(now=now, cfg=cfg, wind=wind, pressure=pressure,
                                   pressure_station=pressure_station, forecast_lines=forecast_lines,
                                   basis=basis, is_offshore=SITE.is_offshore)
    except Exception as e:
        log(f"outlook failed (ignored): {type(e).__name__}")
        return []


def gather(st: dict, now) -> tuple:
    """Fetch everything and make the calls for this moment. Shared by the
    monitor run and the conditions report so the two can never disagree.
    Returns (fc, obs, nws, cond, lightning, snap, gaps, ctx, graphic)."""
    fc = fetch_forecast()
    obs, skipped, readings = fetch_observation()
    nws = fetch_nws()
    marine = fetch_marine() if fc["primary"] else {}

    p = fc["primary"] or {}
    cond = Conditions(wind_kn=p.get("wind"), gust_kn=p.get("gust"), dir_deg=p.get("dir"),
                      precip_in_hr=p.get("precip_in_hr"), vis_mi=p.get("vis_mi"),
                      cape=p.get("cape"), storm=p.get("weather_code") in (95, 96, 99))
    if obs is not None and obs.dir_deg is None and cond.dir_deg is not None:
        # No station with a usable direction answered (the race dock's is not
        # used). Take the forecast's, so the offshore rule still has one.
        obs.dir_deg = cond.dir_deg
        log(f"wind direction taken from the {fc['source']} forecast: no station supplied one")
    lightning, lightning_line, lightning_gap = lightning_status(st, now.timestamp())
    # Forecast rule (off unless the site file switches it on): the hour ahead.
    ahead, hourly = forecast_ahead(fc, obs, now)
    snap = assess(SITE, cond, obs, nws["names"], now, forecast_source=fc["source"],
                  agreement=fc["agreement"], lightning=lightning, ahead=ahead)
    # A main station whose other route (backup_for) answered is not missing.
    covered = {src.params.get("backup_for") for src, _ in readings}
    gaps = data_gap_notes(fc, obs, [s_ for s_ in skipped if s_[3] not in covered], nws)
    disagree = spread_note(readings)
    if disagree:
        gaps.append(disagree)
    if lightning_gap:
        gaps.append(lightning_gap)
    snap["data_gaps"] = gaps

    ctx = {"cond_line": conditions_line(fc["primary"], marine), "obs_line": obs_line(obs),
           "source": fc["source"], "agreement_line": agreement_line(fc["agreement"]),
           "nws_names": nws["names"], "gaps": gaps, "lightning_line": lightning_line,
           "station_lines": reading_lines(readings, skipped),
           "dock_short": dock_short(obs, fc["primary"]), "stations_short": stations_short(readings),
           "fleet_rows": [staff_row(f["label"], f["level"], f["reason"]) for f in snap["fleet"]]}
    ctx["outlook_lines"] = outlook_lines(st, fc, obs, snap, now, hourly=hourly)
    # Extra detail for the status card (status.json / the STATUS_JSON log line).
    snap["stations"] = station_rows(readings, skipped)
    snap["outlook"] = list(ctx["outlook_lines"])
    snap["limits"] = {a.id: {"wind_halt": a.limits.wind_stop, "gust_halt": a.limits.gust_stop,
                             "wind_resume": a.limits.wind_caution, "gust_resume": a.limits.gust_caution,
                             "offshore_halt": a.limits.offshore_stop}
                      for a in SITE.activities}
    log(f"Primary model: {fc['source']} | {ctx['agreement_line']}")
    log(ctx["obs_line"])
    for line in ctx["station_lines"]:          # per-station detail lives in the log, not the email
        log(line.strip())
    if lightning_line:
        log(lightning_line)
    if lightning_active(lightning, SITE):
        log(f"!!! LIGHTNING HALT: {lightning.distance_mi:.1f} mi, {lightning.minutes_ago:.0f} min ago")
    for line in ctx["outlook_lines"]:
        log(f"OUTLOOK: {line}")
    for g in gaps:
        log(f"DATA GAP: {g}")

    graphic = None
    if render_conditions_png and (obs is not None or cond.wind_kn is not None):
        try:
            if obs is not None:
                gw, gg, gd, gs = obs.wind_kn, obs.gust_kn, obs.dir_deg, obs.station
            else:
                gw, gg, gd = cond.wind_kn, cond.gust_kn, cond.dir_deg
                gs = f"{fc['source']} forecast (no station reporting)"
            graphic = render_conditions_png(
                gw, gg, gd, gs, ctx["fleet_rows"],
                arcs=[(a.start, a.end) for a in SITE.offshore_arcs],
                headline=f"{SITE.area_name} conditions")
        except Exception as e:
            log(f"graphic render failed (continuing without it): {e}")
    return fc, obs, nws, cond, lightning, snap, gaps, ctx, graphic


def staff_row(label, level, reason) -> tuple:
    """A fleet-panel row as staff may see it: under two states a craft inside
    the resume zone is simply GO."""
    if TWO_STATE and level == "CAUTION":
        return (label, "GO", "")
    return (label, level, reason)


def staff_word(computed: str, stored: str) -> str:
    """The call in words for a report, given this run's level and the call on file."""
    if not TWO_STATE:
        return LEVEL_WORD[computed]
    if computed == "STOP":
        return "HALT"
    if stored == "STOP":
        return "HALT still in force (waiting for the wind to stay below the resume line)"
    if computed == "CAUTION":
        return "GO (above the resume line and nearing HALT)"
    return "GO"


def step(rec: dict, computed: str, can_step_down: bool) -> tuple:
    """advance(), plus the two-state rule: inside the resume zone a HALT just
    holds. It is under the HALT line but not yet under the resume line, so it
    neither clears nor counts toward clearing."""
    if TWO_STATE and rec.get("level") == "STOP" and computed == "CAUTION":
        return {"level": "STOP", "below_runs": 0, "below_peak": "GO"}, None
    return advance(rec, computed, SITE, can_step_down=can_step_down)


def halt_lines(act_id: str) -> str:
    lim = SITE.activity(act_id).limits
    text = f"HALT is at {lim.wind_stop:g} kn sustained or {lim.gust_stop:g} kn gusts"
    if lim.has_offshore:
        text += f", or {lim.offshore_stop:g} kn when the wind is offshore"
    return text


def manager_recipients() -> list:
    return _recipients("MANAGER_TO")


def send_manager(subject, text, html, png):
    """Email the manager list only. Never a text, never the staff list.
    True sent, False failed, None not set up."""
    to = manager_recipients()
    if not to:
        log("Manager heads-up not sent: the MANAGER_TO secret is not set.")
        return None
    if DRY_RUN:
        log(f"[DRY RUN] would send to the manager only: {subject}\n{text}\n[DRY RUN] end of message")
        return True
    keep = os.environ.get("EMAIL_TO")
    os.environ["EMAIL_TO"] = ",".join(to)
    try:
        return send_email(subject, text, html, png)
    finally:
        if keep is None:
            os.environ.pop("EMAIL_TO", None)
        else:
            os.environ["EMAIL_TO"] = keep


def manager_headsup(act, ctx, ts, graphic, st, now_epoch) -> None:
    """Wind has climbed into the zone between the resume line and the HALT
    line. Tell the manager; staff are told nothing. Never raises."""
    try:
        last = (st.get("headsup") or {}).get(act["id"], 0)
        if now_epoch - last < HEADSUP_GAP_MIN * 60:
            log(f"{act['label']}: heads-up already sent {round((now_epoch - last) / 60)} min ago; not repeated")
            return
        label, tag = act["label"], SITE.short_name
        subject = f"🔔 {tag} manager heads-up — {label} nearing HALT"
        lead = f"Manager only. {label}: wind nearing the HALT line at {ts}. Still GO; staff not told."
        reasons = list(act["headline_reasons"]) + [halt_lines(act["id"])]
        text, html = build_message(lead, reasons, ctx, graphic is not None, reasons_title="Where it stands")
        if send_manager(subject, text, html, graphic) is True:
            st.setdefault("headsup", {})[act["id"]] = now_epoch
            log(f"HEADS-UP (manager only): {label}")
    except Exception as e:
        log(f"manager heads-up failed (ignored): {type(e).__name__}: {e}")


def run() -> dict:
    """One monitor cycle. Returns a summary dict (used by tests and the log)."""
    now = now_local()
    ts = now.strftime("%-I:%M %p")
    st = load_state()

    if not in_operating_hours(SITE, now.hour) and not DRY_RUN:   # dry runs check any time
        # Closed: reset to GO so a bad morning triggers a fresh alert at opening.
        for rec in st["activities"].values():
            rec.update(level="GO", below_runs=0, below_peak="GO")
        save_state(st)
        log(f"Outside operating hours ({now:%H:%M}); state reset, no checks.")
        return {"open": False, "sent": [], "degraded": []}

    fc, obs, nws, cond, lightning, snap, gaps, ctx, graphic = gather(st, now)
    on_file = {k: dict(v) for k, v in st["activities"].items()}     # the calls before this run

    if TWO_STATE and not st.get("headsup_on") and manager_recipients():
        # Sent once, the first run that finds MANAGER_TO: proof the heads-up can reach the manager.
        body = (f"The {SITE.short_name} weather monitor can now send you manager heads-ups. You will get one "
                f"when the wind climbs to within reach of a HALT line, at most once every "
                f"{HEADSUP_GAP_MIN:g} minutes per activity. Staff do not receive them.\n\n"
                + "\n".join(f"{a.label}: {halt_lines(a.id)}." for a in SITE.activities))
        if send_manager(f"🔔 {SITE.short_name} manager heads-up is switched on", body, None, None) is True:
            st["headsup_on"] = True
            save_state(st)

    sent = []
    # A lightning halt goes out even if every wind source is down.
    have_wind = (obs is not None or cond.wind_kn is not None
                 or lightning_active(lightning, SITE))
    if not have_wind:
        log("!!! No wind data from any source — holding the last call, no changes sent.")
    else:
        # Stepping DOWN needs a complete picture: if the forecast (storm, rain,
        # visibility) or any NWS query failed, a HALT for one of those reasons
        # can't be confirmed gone, so hold instead of counting toward a clear.
        checks_complete = fc["primary"] is not None and nws["ok"]
        if not checks_complete:
            log("Checks incomplete this run — no step-down or all-clear allowed.")
        for act in snap["activities"]:
            rec = st["activities"][act["id"]]
            new_rec, action = step(rec, act["level"], checks_complete)
            if action is None:
                if TWO_STATE and rec["level"] == "GO" and new_rec["level"] == "CAUTION":
                    manager_headsup(act, ctx, ts, graphic, st, now.timestamp())
                log(f"{act['label']}: {rec['level']} -> {act['level']} "
                    f"(stored {new_rec['level']}, no notice)")
                st["activities"][act["id"]] = new_rec
                continue
            result = notify(action, act, rec["level"], new_rec["level"], ctx, ts, graphic)
            if result is False:
                log(f"!!! {act['label']}: notice failed to send — will retry next run")
                continue                                # keep old record => retry
            st["activities"][act["id"]] = new_rec
            sent.append((act["id"], action, new_rec["level"]))
            save_state(st)          # record it now, so a later crash can't re-send it

    down = update_health(st, {"forecast": fc["primary"] is not None,
                              "observation": obs is not None, "nws": nws["ok"]}, ts)
    save_state(st)
    # Where the monitor itself stands. A dry run changes nothing, so it reports
    # the calls on file (what staff were last told) beside what it reads now.
    snap["monitor"] = {
        "dry_run": DRY_RUN, "two_state": TWO_STATE, "clear_confirm_runs": SITE.clear_confirm_runs,
        "sent_this_run": [{"activity": a, "action": act, "level": lvl} for a, act, lvl in sent],
        "activities": [{"id": a["id"], "label": a["label"], "reads_now": a["level"],
                        "on_file_before": on_file[a["id"]]["level"],
                        "on_file": (on_file if DRY_RUN else st["activities"])[a["id"]]["level"],
                        "below_runs": (on_file if DRY_RUN else st["activities"])[a["id"]].get("below_runs", 0),
                        "reasons": a["headline_reasons"]}
                       for a in snap["activities"]]}
    log("STATUS_JSON " + json.dumps(snap, separators=(",", ":")))
    try:
        STATUS_FILE.write_text(json.dumps(snap, indent=2) + "\n")
    except Exception as e:
        log(f"status.json write failed (ignored): {e}")
    if DRY_RUN:
        log("[DRY RUN] calls: " + ", ".join(
                f"{a['label']} {staff_word(a['level'], st['activities'][a['id']]['level'])}"
                for a in snap["activities"])
            + " | fleet: " + ", ".join(f"{lab} {LEVEL_WORD[lvl]}" for lab, lvl, _ in ctx["fleet_rows"]))
    return {"open": True, "sent": sent, "degraded": down, "gaps": gaps, "snapshot": snap}


def notify(action, act, was, level, ctx, ts, graphic):
    label = act["label"]
    # measured reasons first: what the dock reads outranks what the forecast expects
    act = dict(act, headline_reasons=sorted(act["headline_reasons"], key=lambda r: " — MEASURED" not in r))
    tag = SITE.short_name
    if action == "ease":
        subject = f"🟡 {tag} CAUTION — {label} (eased from HALT)"
        lead = (f"{label} at {SITE.area_name} eased from HALT to CAUTION as of {ts}. "
                f"Conditions are still near limits — not an all-clear.")
        reasons = act["headline_reasons"]
        sms = f"{subject}. ({ts}) {ctx['cond_line']}"
    elif action == "alert":
        if level == "STOP":
            subject = f"⚠️ {tag} HALT — {label}"
            lead = f"Halt {label} at {SITE.area_name} as of {ts}."
        else:
            subject = f"🟡 {tag} CAUTION — {label}"
            lead = (f"Use caution for {label} at {SITE.area_name} as of {ts} — conditions are "
                    f"approaching limits.")
        reasons = act["headline_reasons"]
        sms = (f"{subject}. {'; '.join(short_reason(r) for r in reasons[:3])}. ({ts}) {ctx['cond_line']}"
               + (" [DATA GAPS]" if ctx["gaps"] else ""))
    else:
        subject = f"✅ {tag} CLEAR — {label}"
        lead = f"{label} cleared to operate as of {ts}."
        reasons = []
        sms = f"{subject} OK. ({ts}) {ctx['cond_line']}"
    text, html = build_message(lead, reasons, ctx, graphic is not None)
    log(f"{action.upper()}: {label} {was} -> {level}")
    return deliver(subject, sms, text, html, graphic)


def main():
    try:
        summary = run()
    except Exception:
        tb = traceback.format_exc()
        print(tb, file=sys.stderr)
        ping_healthcheck(True, tb)
        sys.exit(1)
    ping_healthcheck(bool(summary.get("degraded")),
                     json.dumps({k: summary.get(k) for k in ("open", "sent", "degraded", "gaps")}))


def conditions_report() -> int:
    """`python monitor.py --report`: run every real check and EMAIL the full
    picture as a clearly-marked test. Changes no stored status, sends no texts,
    and never counts as an alert. Works outside operating hours too."""
    now = now_local()
    ts = now.strftime("%-I:%M %p")
    st = load_state()
    fc, obs, nws, cond, lightning, snap, gaps, ctx, graphic = gather(st, now)
    reasons = []
    for act in snap["activities"]:
        why = "; ".join(short_reason(r) for r in act["headline_reasons"][:3]) or "within limits"
        stored = st["activities"][act["id"]]["level"]
        line = f"{act['label']}: {staff_word(act['level'], stored)} ({why})"
        if not TWO_STATE and stored != act["level"]:
            line += f" (last alert sent to staff: {LEVEL_WORD[stored]})"
        reasons.append(line)

    tag = SITE.short_name
    subject = f"🧪 {tag} conditions report (test) — {ts}"
    lead = (f"TEST REPORT — current conditions at {SITE.area_name} as of {now:%a %b %-d}, {ts}. "
            f"This is a manual test run: no status was changed and no alert was triggered.")
    text, html = build_message(lead, reasons, ctx, graphic is not None,
                               reasons_title="Current calls")
    print(text)
    if DRY_RUN:
        log("[DRY RUN] report not emailed")
        return 0
    sent = send_email(subject, text, html, graphic)
    if sent is True:
        return 0
    log("!!! Report email was not sent — " +
        ("email is not configured" if sent is None else "the mail server refused it"))
    return 1


def station_report() -> int:
    """`python monitor.py --stations`: every station in the site file, side by
    side, including ones switched off. Reads only: no alerts, no state change."""
    from wxcore.config import site_from_dict
    raw = json.loads(Path(os.environ.get("SITE_FILE") or ROOT / "sites" / "wfc.json").read_text())
    off = {s["id"] for s in raw.get("observation_sources", []) if s.get("enabled", True) is False}
    for s in raw.get("observation_sources", []):
        s["enabled"] = True
    site = site_from_dict(raw)
    print(f"Station check for {site.name} at {now_local():%a %b %d %I:%M %p %Z}\n")
    print(f"{'#':>2}  {'Station':<34} {'Wind':>7} {'Gust':>7} {'From':>5} {'Age':>7}  Notes")
    ok = 0
    for i, src in enumerate(site.observation_sources, 1):
        tag = "OFF in settings. " if src.id in off else ""
        fn = OBS_FETCHERS.get(src.type)
        try:
            if fn is None:
                raise SourceError(f"unsupported source type '{src.type}'")
            o = fn(src)
        except (SourceError, KeyError, ValueError) as e:
            print(f"{i:>2}  {src.label:<34} {'--':>7} {'--':>7} {'--':>5} {'--':>7}  {tag}FAILED: {e}")
            continue
        ok += 1
        gust = f"{o.gust_kn:.0f} kn" if o.gust_kn is not None else "none"
        note = tag + f"weight {station_weight(src):g}"
        note += f", counted {src.exposure_offset_kn:g} kn lower (exposed)" if src.exposure_offset_kn else ""
        if o.gust_kn is None and o.peak_gust_kn is not None:
            note += f" day peak {o.peak_gust_kn:.0f} kn"
        print(f"{i:>2}  {src.label:<34} {o.wind_kn:>4.0f} kn {gust:>7} {compass(o.dir_deg):>5} "
              f"{o.age_min:>4.0f} min  {note}")
    # Candidates: what else Weather Underground has near the dock, with a live
    # reading for each one not already in the settings file.
    if nearby_stations is not None:
        import math
        have = {str(s.params.get("station", "")).upper() for s in site.observation_sources}
        print("\nOther Weather Underground stations near the dock (not in the settings file):")
        try:
            near = [n for n in nearby_stations(site.lat, site.lon, session=HTTP)
                    if n["id"].upper() not in have][:12]
            if not near:
                print("  none listed")
            for n in near:
                where = ""
                if n["lat"] is not None and n["lon"] is not None:
                    dy = n["lat"] - site.lat
                    dx = (n["lon"] - site.lon) * math.cos(math.radians(site.lat))
                    where = f"{compass(math.degrees(math.atan2(dx, dy)) % 360)} of dock"
                dist = "" if n["miles"] is None else f"{n['miles']:.1f} mi"
                try:
                    w = fetch_wu(n["id"], session=HTTP)
                    age = (time.time() - w["observed_epoch"]) / 60
                    g = "none" if w["gust_kn"] is None else f"{w['gust_kn']:.0f} kn"
                    live = (f"{w['wind_kn']:.0f} kn, gust {g}, from {compass(w['wind_dir_deg'])}, "
                            f"{age:.0f} min ago, elev {w['elev_ft'] if w['elev_ft'] is not None else '?'} ft")
                except Exception as e:
                    live = f"no reading ({e if isinstance(e, WUUnavailable) else type(e).__name__})"
                print(f"  {n['id']:<12} {str(n['name'] or '')[:28]:<28} {dist:>7} {where:<12} {live}")
        except Exception as e:
            print(f"  could not list them ({e if isinstance(e, WUUnavailable) else type(e).__name__})")

    if site.shared.lightning_stop_mi is not None:
        _, line, gap = lightning_status({"lightning": None}, time.time())
        print("\n" + (line or gap or "Lightning: not checked"))
    print(f"\n{ok} of {len(site.observation_sources)} stations answered. "
          f"The monitor blends every station that answers and isn't switched off, by weight.")
    return 0 if ok else 1


if __name__ == "__main__":
    if "--stations" in sys.argv[1:]:
        sys.exit(station_report())
    if "--report" in sys.argv[1:]:
        sys.exit(conditions_report())
    main()
