#!/usr/bin/env python3
"""
briefing.py — the WFC storm briefing.

PURPOSE: protecting boats, docks and gear. This is NOT the go / no-go monitor
(monitor.py does that every 10 minutes). The briefing looks up to three days
ahead and emails a short heads-up when the forecast models AGREE that strong
wind is coming to West Harbor, or when the National Weather Service issues a
high-wind or storm watch or warning, so there is time to secure the moorings,
floats, racks and boats before it arrives.

How it decides (every number lives under "briefing" in sites/wfc.json)
  - Pulls the hourly forecast for the dock from every model listed there
    (HRRR, GFS, ECMWF, AIFS, ICON, NBM ...). These are point forecasts for
    West Harbor itself, not the open Sound.
  - An hour counts as "agreed" when at least gust_agree_count models show
    gusts at or above gust_kn, OR at least agree_fraction of the models show
    sustained wind at or above wind_kn. (Models run light on sustained wind
    at a sheltered harbor point; their gusts carry the storm signal.)
  - EXPOSED DIRECTIONS: a model that has the wind coming from one of the
    "exposed" directions (the east, where the docks have open water) is
    judged against lower numbers. Each model votes with its own direction.
  - Agreed hours close together form one EVENT with a start, peak and end.
  - LEVELS: every event has a level. Level 1 is the base rule above and has
    to last min_hours. Each higher level in "levels" has its own gust number
    and its own, shorter, minimum duration, so a brief violent squall still
    counts.
  - NWS: an active alert whose name is in "nws_triggers" (High Wind Watch,
    Storm Warning ...) starts a briefing on the very next run, whatever the
    models say. Other wind and marine alerts are listed in the email only.
  - Wave height in West Harbor is ESTIMATED from the forecast wind and the
    open-water distance (fetch) in that direction. No model resolves the
    harbor, so treat it as a rough guide.

What it sends for one storm
  - A first notice the first time the storm is agreed (or NWS triggers it).
  - A day-before briefing at the first scheduled check inside
    daybefore_hours of the start. Always, even if nothing changed: the
    high-resolution model only reaches 48 hours, so this is the first email
    built on the best data.
  - An update when the storm steps up a level, forecast gusts rise by
    update_gust_kn, the start moves update_sooner_hours earlier, or NWS
    goes from nothing to a watch, or from a watch to a warning.
  - A stand-down note if it drops out of the forecast before it arrives.
  Nothing is sent once the storm has started.

Ways to run it
  python briefing.py --due       exit 0 if a scheduled check is due now OR a
                                 new NWS trigger alert is out, else 1
  python briefing.py --auto      the real check, as described above
  python briefing.py --backtest  how often the rule would have fired over the
                                 past year, for a range of levels (no email)
  python briefing.py --preview   always email the current picture, marked
                                 PREVIEW; changes nothing
  python briefing.py --print     print the analysis and save the chart as
                                 briefing.png; send nothing

State lives under the "briefing" key of state.json (monitor.py preserves it).
"""

from __future__ import annotations

import json
import math
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
SITE_FILE = Path(os.environ.get("SITE_FILE") or ROOT / "sites" / "wfc.json")
STATE_FILE = ROOT / "state.json"
OPEN_METEO = "https://api.open-meteo.com/v1/forecast"
OPEN_METEO_PAST = "https://historical-forecast-api.open-meteo.com/v1/forecast"

COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
           "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]

NWS_ALERTS = "https://api.weather.gov/alerts/active"
NWS_USER_AGENT = "WFC-weather-monitor (ops@thewaterfrontcenter.org)"

DEFAULTS = {
    "wind_kn": 22, "gust_kn": None, "gust_agree_count": None, "min_hours": 3, "horizon_hours": 72, "agree_fraction": 0.6, "min_models": 2,
    "check_hours": [6, 15], "lead_hours": 6, "wave_flag_ft": 2.0, "merge_gap_hours": 3,
    # Level 1 is the base rule (wind_kn / gust_kn / min_hours). Its name:
    "level_name": "Blow",
    # Higher levels, weakest first: [{"name": "Gale", "gust_kn": 40, "min_hours": 2}, ...]
    "levels": [],
    # Lower numbers for wind from the exposed directions:
    # {"dirs": ["NNE", "NE", "ENE", "E"], "gust_kn": 25, "wind_kn": 16}
    "exposed": None,
    # Updates for a storm already briefed
    "update_gust_kn": 8, "update_sooner_hours": 6, "daybefore_hours": 30, "max_updates": 4,
    # NWS alerts that start a briefing by themselves. Exact event names.
    "nws_triggers": ["High Wind Watch", "High Wind Warning", "Storm Watch", "Storm Warning",
                     "Hurricane Force Wind Watch", "Hurricane Force Wind Warning",
                     "Tropical Storm Watch", "Tropical Storm Warning",
                     "Hurricane Watch", "Hurricane Warning"],
    # Other active alerts are listed in the email if their name holds one of these words.
    "nws_show_words": ["Wind", "Gale", "Storm", "Marine", "Small Craft", "Hurricane", "Tropical",
                       "Coastal Flood", "Tornado"],
    "models": [
        {"name": "HRRR", "id": "ncep_hrrr_conus"},
        {"name": "GFS", "id": "gfs_seamless"},
        {"name": "ECMWF", "id": "ecmwf_ifs025"},
        {"name": "AIFS", "id": "ecmwf_aifs025_single"},
        {"name": "ICON", "id": "icon_seamless"},
        {"name": "NBM", "id": "ncep_nbm_conus"},
    ],
    # Open-water distance from the docks, nautical miles, by the direction the
    # wind comes FROM. Estimates: correct them from local knowledge.
    "fetch_nm": {"N": 1.6, "NNE": 1.2, "NE": 1.5, "ENE": 2.5, "E": 1.2, "ESE": 0.5,
                 "SE": 0.2, "SSE": 0.2, "S": 0.1, "SSW": 0.1, "SW": 0.1, "WSW": 0.1,
                 "W": 0.2, "WNW": 0.3, "NW": 0.5, "NNW": 0.9},
    "assets": [],
}


def compass(d) -> str:
    return "—" if d is None else COMPASS[round((d % 360) / 22.5) % 16]


def load_config() -> tuple:
    raw = json.loads(SITE_FILE.read_text())
    cfg = dict(DEFAULTS)
    cfg.update(raw.get("briefing") or {})
    return raw, cfg


# ============================================================================
# Pure analysis (no network, no clock): tested offline
# ============================================================================
def circ_mean(degs: list) -> Optional[float]:
    vals = [d for d in degs if d is not None]
    if not vals:
        return None
    x = sum(math.sin(math.radians(d)) for d in vals)
    y = sum(math.cos(math.radians(d)) for d in vals)
    if abs(x) < 1e-9 and abs(y) < 1e-9:
        return None
    return math.degrees(math.atan2(x, y)) % 360


def median(vals: list) -> Optional[float]:
    v = sorted(x for x in vals if x is not None)
    if not v:
        return None
    n = len(v)
    return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2


def fetch_for(direction: Optional[float], fetch_nm: dict) -> float:
    """Fetch (nm) for a wind direction, interpolated between the 16 points."""
    if direction is None:
        return 0.0
    pos = (direction % 360) / 22.5
    i = int(math.floor(pos)) % 16
    frac = pos - math.floor(pos)
    a = float(fetch_nm.get(COMPASS[i], 0) or 0)
    b = float(fetch_nm.get(COMPASS[(i + 1) % 16], 0) or 0)
    return a + (b - a) * frac


def wave_ft(wind_kn: Optional[float], fetch_nm: float) -> Optional[float]:
    """Fetch-limited significant wave height, feet (deep-water SMB/JONSWAP
    growth curve). A harbor estimate from wind and fetch only: no swell, no
    shoaling, no reflection off bulkheads."""
    if wind_kn is None or wind_kn <= 0 or fetch_nm <= 0:
        return 0.0 if wind_kn is not None else None
    g, u, f = 9.81, wind_kn * 0.514444, fetch_nm * 1852.0
    hs = 0.0016 * u * math.sqrt(f / g)
    hs = min(hs, 0.2433 * u * u / g)            # fully-developed cap
    return hs * 3.28084


def level_names(cfg: dict) -> list:
    """Names by level number. 0 is a storm known only from an NWS alert."""
    return (["NWS alert", str(cfg.get("level_name") or "Blow")] +
            [str(l.get("name") or f"Level {i + 2}") for i, l in enumerate(cfg.get("levels") or [])])


def analyze(times: list, models: dict, cfg: dict) -> dict:
    """times: list of aware datetimes (hourly). models: {name: {"wind": [...],
    "gust": [...], "dir": [...]}} aligned to times, None where a model has no
    value. Returns the consensus series, per-model summary and agreed events."""
    thr, gthr = cfg.get("wind_kn"), cfg.get("gust_kn")
    frac, min_models = cfg["agree_fraction"], cfg["min_models"]
    gcount = cfg.get("gust_agree_count")
    ex = cfg.get("exposed") or {}
    ex_dirs = set(ex.get("dirs") or [])
    ex_w, ex_g = ex.get("wind_kn"), ex.get("gust_kn")
    levels = cfg.get("levels") or []
    names = level_names(cfg)
    n = len(times)
    cons_w, cons_g, cons_d, lo, hi, agree, covered, waves = [], [], [], [], [], [], [], []
    agree_w, agree_g, low_only = [], [], []
    lvl = [[] for _ in levels]

    def bar(base, low, d):
        """The number ONE model's reading is judged against: the lower one
        when that model has the wind coming from an exposed direction."""
        if low is not None and d is not None and compass(d) in ex_dirs:
            return low if base is None else min(base, low)
        return base

    def over_bar(v, base, low, d):
        b = bar(base, low, d)
        return v is not None and b is not None and v >= b

    def by_fraction(over, total):
        return total >= min_models and over > 0 and over >= math.ceil(total * frac - 1e-9)

    def by_count(over, total):
        if gcount:                               # a fixed number of models, e.g. "3 models"
            return over >= gcount
        return by_fraction(over, total)

    ms = list(models.values())
    for i in range(n):
        w = [m["wind"][i] for m in ms if m["wind"][i] is not None]
        g = [m["gust"][i] for m in ms if m["gust"][i] is not None]
        d = [m["dir"][i] for m in ms if m["wind"][i] is not None]
        cw, cd = median(w), circ_mean(d)
        cons_w.append(cw); cons_g.append(median(g)); cons_d.append(cd)
        lo.append(min(w) if w else None); hi.append(max(w) if w else None)
        covered.append(len(w))
        aw = by_fraction(sum(1 for m in ms if over_bar(m["wind"][i], thr, ex_w, m["dir"][i])), len(w))
        ag = by_count(sum(1 for m in ms if over_bar(m["gust"][i], gthr, ex_g, m["dir"][i])), len(g))
        # the same test without the exposed-direction allowance, to know when it made the difference
        base = (by_fraction(sum(1 for v in w if thr is not None and v >= thr), len(w)) or
                by_count(sum(1 for v in g if gthr is not None and v >= gthr), len(g)))
        higher = False
        for k, L in enumerate(levels):
            on = by_count(sum(1 for v in g if v >= L["gust_kn"]), len(g))
            lvl[k].append(on)
            higher = higher or on
        agree_w.append(aw); agree_g.append(ag); agree.append(aw or ag or higher)
        low_only.append((aw or ag) and not base and not higher)
        waves.append(wave_ft(cw, fetch_for(cd, cfg["fetch_nm"])))

    # contiguous agreed hours -> events, merging short gaps
    events, start = [], None
    for i in range(n + 1):
        on = i < n and agree[i]
        if on and start is None:
            start = i
        if not on and start is not None:
            events.append([start, i - 1]); start = None
    merged = []
    for ev in events:
        if merged and ev[0] - merged[-1][1] - 1 <= cfg["merge_gap_hours"]:
            merged[-1][1] = ev[1]
        else:
            merged.append(ev)

    out_events = []
    for a, b in merged:
        idx = range(a, b + 1)
        # Level 1 has to last (a storm, not a passing gust front). A higher
        # level needs fewer hours the stronger it is, and the highest one met wins.
        level = 1 if b - a + 1 >= cfg.get("min_hours", 1) else 0
        for k, L in enumerate(levels):
            if sum(1 for i in idx if lvl[k][i]) >= L.get("min_hours", 1):
                level = k + 2
        if level == 0:
            continue
        pk = max(idx, key=lambda i: cons_w[i] or 0)
        gusts = [cons_g[i] for i in idx if cons_g[i] is not None]
        wv = [(waves[i] or 0, i) for i in idx]
        top = max(max((m["wind"][i] or 0) for m in ms) for i in idx)
        top_g = max(max((m["gust"][i] or 0) for m in ms) for i in idx)
        out_events.append({
            "start": times[a], "end": times[b] + timedelta(hours=1), "hours": b - a + 1,
            "by": ("both" if any(agree_w[i] for i in idx) and any(agree_g[i] for i in idx)
                   else "gusts" if any(agree_g[i] for i in idx) else "sustained"),
            "level": level, "level_name": names[level],
            "low_only": all(low_only[i] for i in idx if agree[i]),
            "i0": a, "i1": b,
            "peak_kn": cons_w[pk], "peak_time": times[pk],
            "peak_gust_kn": max(gusts) if gusts else None,
            "top_model_kn": top, "top_model_gust_kn": top_g or None,
            "dir": circ_mean([cons_d[i] for i in idx]),
            "wave_ft": max(wv)[0], "wave_time": times[max(wv)[1]],
        })

    def model_over(m, i):
        return (over_bar(m["wind"][i], thr, ex_w, m["dir"][i]) or
                over_bar(m["gust"][i], gthr, ex_g, m["dir"][i]))

    per_model = []
    for name, m in models.items():
        w = [x for x in m["wind"] if x is not None]
        g = [x for x in m["gust"] if x is not None]
        over = [i for i in range(n) if model_over(m, i)]
        per_model.append({
            "name": name, "peak_kn": max(w) if w else None, "peak_gust_kn": max(g) if g else None,
            "hours_over": len(over), "first_over": times[over[0]] if over else None,
            "hours_covered": len(w)})

    split = [times[i] for i in range(n) if not agree[i] and any(model_over(m, i) for m in ms)]
    return {"times": times, "wind": cons_w, "gust": cons_g, "dir": cons_d, "lo": lo, "hi": hi,
            "agree": agree, "agree_wind": agree_w, "agree_gust": agree_g, "low_only": low_only,
            "level_flags": lvl,
            "covered": covered, "wave": waves, "events": out_events,
            "per_model": per_model, "split_hours": split,
            # the FIRST storm is the one to act on; later ones are listed after it
            "main": out_events[0] if out_events else None}


def secure_by(start: datetime, lead_hours: float) -> datetime:
    """When to have everything secured: lead_hours before onset, pulled back
    to 5 PM if that would land overnight (nobody secures a float at 2 AM)."""
    t = start - timedelta(hours=lead_hours)
    if t.hour < 7:
        t = (t - timedelta(days=1)).replace(hour=17, minute=0)
    elif t.hour >= 19:
        t = t.replace(hour=17, minute=0)
    return t


def assets_to_secure(ev: dict, an: dict, cfg: dict) -> list:
    """Asset lines whose trigger is met during the event. A trigger may set
    gust_kn, wind_kn and/or wave_ft, plus an optional list of directions."""
    out = []
    idx = range(ev["i0"], ev["i1"] + 1)
    for a in cfg.get("assets") or []:
        t = a.get("when") or {}
        dirs = set(t.get("dirs") or [])
        hit = False
        for i in idx:
            if dirs and compass(an["dir"][i]) not in dirs:
                continue
            ok = True
            if "wind_kn" in t and (an["wind"][i] or 0) < t["wind_kn"]: ok = False
            if "gust_kn" in t and (an["gust"][i] or 0) < t["gust_kn"]: ok = False
            if "wave_ft" in t and (an["wave"][i] or 0) < t["wave_ft"]: ok = False
            if ok:
                hit = True
                break
        if hit:
            out.append((a.get("label", "Asset"), a.get("action", "")))
    return out


def event_signature(ev: Optional[dict]) -> Optional[dict]:
    if ev is None:
        return None
    return {"start": ev["start"].isoformat(timespec="minutes"),
            "end": ev["end"].isoformat(timespec="minutes"), "peak": round(ev["peak_kn"] or 0),
            "gust": round(ev["peak_gust_kn"] or 0), "level": ev.get("level", 1)}


def nws_signature(alerts: list) -> Optional[dict]:
    """A storm known only from NWS trigger alerts (level 0): its window is theirs."""
    starts = [a["onset"] for a in alerts if a.get("onset")]
    if not starts:
        return None
    start = min(starts)
    ends = [a["ends"] for a in alerts if a.get("ends")]
    end = max(ends) if ends else start + timedelta(hours=12)
    return {"start": start.isoformat(timespec="minutes"), "end": max(end, start).isoformat(timespec="minutes"),
            "peak": 0, "gust": 0, "level": 0}


def _t(s) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(s)
    except Exception:
        return None


def same_storm(prev: Optional[dict], cur: Optional[dict], slack_hours: float = 12) -> bool:
    """True when the storm in today's forecast is the one already briefed:
    the two time windows overlap, allowing for the forecast sliding a bit."""
    if not prev or not cur:
        return False
    ps, pe, cs, ce = _t(prev.get("start")), _t(prev.get("end")), _t(cur.get("start")), _t(cur.get("end"))
    if None in (ps, pe, cs, ce):
        return False
    slack = timedelta(hours=slack_hours)
    return cs <= pe + slack and ce >= ps - slack


def update_reasons(prev: dict, cur: dict, cfg: dict) -> list:
    """Why a storm that has already been briefed is worth another email, as
    short phrases. Empty = nothing has changed enough. (The NWS and
    day-before reasons are added by the caller: they need the clock.)"""
    names = level_names(cfg)
    name = lambda k: names[max(0, min(int(k), len(names) - 1))]
    out = []
    pl, cl = prev.get("level", 1), cur.get("level", 1)
    if cl > pl:
        if pl == 0:
            out.append(f"the forecast models now agree on {name(cl).lower()}-level wind at the dock")
        else:
            out.append(f"it has stepped up from {name(pl).lower()} to {name(cl).lower()} level")
    pg, cg = prev.get("gust"), cur.get("gust") or 0
    if pl >= 1 and isinstance(pg, (int, float)) and cg >= pg + cfg["update_gust_kn"]:
        out.append(f"forecast gusts are up from {pg:g} to {cg:g} kn")
    ps, cs = _t(prev.get("start")), _t(cur.get("start"))
    if ps is not None and cs is not None and ps - cs >= timedelta(hours=cfg["update_sooner_hours"]):
        out.append(f"it now starts about {round((ps - cs).total_seconds() / 3600)} hours sooner")
    return out


def in_daybefore_window(start: Optional[datetime], now: datetime, cfg: dict, slack_hours: float = 0) -> bool:
    """True from daybefore_hours (+ slack) ahead of the start until the start."""
    return (start is not None and
            timedelta(0) < start - now <= timedelta(hours=cfg["daybefore_hours"] + slack_hours))


# ============================================================================
# Wording
# ============================================================================
def fmt_when(t: datetime, now: datetime) -> str:
    """'Fri 2 AM', 'Thu noon', 'Sat midnight' — always the weekday, so an
    email read the next morning still means what it said."""
    if t.minute == 0 and t.hour == 12:
        hour = "noon"
    elif t.minute == 0 and t.hour == 0:
        hour = "midnight"
    else:
        hour = t.strftime("%-I %p") if t.minute == 0 else t.strftime("%-I:%M %p")
    return f"{t.strftime('%a')} {hour}"


def r(v) -> str:
    return "—" if v is None else f"{round(v)}"


def dirs_text(dirs: list) -> str:
    """['NNE', 'NE', 'ENE', 'E'] -> 'NNE to E'; anything not in one run is listed."""
    idx = sorted({COMPASS.index(d) for d in dirs if d in COMPASS})
    if not idx:
        return ""
    if len(idx) == 1:
        return COMPASS[idx[0]]
    for k in range(len(idx)):                    # try each as the start of one clockwise run
        run = idx[k:] + idx[:k]
        if all((run[j + 1] - run[j]) % 16 == 1 for j in range(len(run) - 1)):
            return f"{COMPASS[run[0]]} to {COMPASS[run[-1]]}"
    return ", ".join(COMPASS[i] for i in idx)


def level_text(cfg: dict) -> str:
    """The base (level 1) rule in words."""
    parts = []
    if cfg.get("gust_kn") is not None:
        n = cfg.get("gust_agree_count")
        parts.append(f"gusts {cfg['gust_kn']:g}+ kn" + (f" in at least {n} models" if n else ""))
    if cfg.get("wind_kn") is not None:
        parts.append(f"{cfg['wind_kn']:g}+ kn sustained")
    text = " or ".join(parts)
    low = exposed_text(cfg)
    if low:
        text += f" ({low})"
    return text


def exposed_text(cfg: dict) -> str:
    """'gusts 25+ kn or 16+ kn sustained when the wind is from the NNE to E', or ''."""
    ex = cfg.get("exposed") or {}
    low = []
    if ex.get("gust_kn") is not None:
        low.append(f"gusts {ex['gust_kn']:g}+ kn")
    if ex.get("wind_kn") is not None:
        low.append(f"{ex['wind_kn']:g}+ kn sustained")
    where = dirs_text(ex.get("dirs") or [])
    if not low or not where:
        return ""
    return f"{' or '.join(low)} when the wind is from the {where}"


def gust_range(ev: dict) -> str:
    """'gusts 38 to 49 kn': the middle of the models to the strongest one."""
    mid, top = ev.get("peak_gust_kn"), ev.get("top_model_gust_kn")
    if mid is None and top is None:
        return ""
    if mid is None or top is None or round(top) <= round(mid):
        return f"gusts near {r(mid if mid is not None else top)} kn"
    return f"gusts {r(mid)} to {r(top)} kn"


def current_line(cur: Optional[dict], an: dict) -> str:
    """One bullet: what the WFC dock station reads right now, next to what
    the models have for this hour."""
    if not cur:
        return ""
    if cur.get("error"):
        return f"Right now at the WFC race dock: station not reporting ({cur['error']})."
    gust = f", gusting {r(cur['gust_kn'])}" if cur.get("gust_kn") is not None else ""
    frm = f" from the {compass(cur['dir'])}" if cur.get("dir") is not None else ""
    line = (f"Right now at the WFC race dock: {r(cur['wind_kn'])} kn{gust}{frm} "
            f"(station reading, {round(cur.get('age_min', 0))} min ago).")
    if an["wind"] and an["wind"][0] is not None:
        mg = f", gusts {r(an['gust'][0])}" if an["gust"][0] is not None else ""
        line += f" The models have {r(an['wind'][0])} kn{mg} for this hour."
    return line


def build_bullets(an: dict, cfg: dict, now: datetime) -> tuple:
    """(headline, [bullet, ...]) for the first storm, or a quiet summary."""
    ev, level = an["main"], level_text(cfg)
    n_models = len(an["per_model"])
    if ev is None:
        peak = max((x for x in an["wind"] if x is not None), default=None)
        i = an["wind"].index(peak) if peak is not None else None
        head = f"No storm-level wind agreed for West Harbor in the next {cfg['horizon_hours']} hours"
        bullets = []
        if peak is not None:
            gmax = max((g for g in an["gust"] if g is not None), default=None)
            gtxt = f", gusts to {r(gmax)}" if gmax is not None else ""
            bullets.append(f"Strongest wind the models agree on: {r(peak)} kn sustained{gtxt}, from the "
                           f"{compass(an['dir'][i])}, {fmt_when(an['times'][i], now)}.")
        bullets.append(f"Briefing level is {level}, for at least {cfg['min_hours']} hours.")
        lone = [m for m in an["per_model"] if m["hours_over"]]
        if lone:
            bullets.append("Not agreed, but some models reach briefing level: " +
                           ", ".join(m["name"] for m in lone) + f" ({len(lone)} of {n_models}).")
        return head, bullets

    over = [m for m in an["per_model"] if m["hours_over"]]
    under = [m for m in an["per_model"] if not m["hours_over"]]
    d = compass(ev["dir"])
    grange = gust_range(ev)
    # A window that runs to the last forecast hour has not ended: the models
    # simply stop there. Say so instead of printing a made-up end time.
    open_end = ev["i1"] >= len(an["times"]) - 1
    last = fmt_when(an["times"][-1], now)
    span = (f"from {fmt_when(ev['start'], now)}" if open_end else
            f"{fmt_when(ev['start'], now)} to {fmt_when(ev['end'], now)}")
    head = f"{ev['level_name']}: {d} wind in West Harbor, {span}" + (f", {grange}" if grange else "")
    sb = secure_by(ev["start"], cfg["lead_hours"])
    mid = f"{r(ev['peak_kn'])} kn sustained" + (f", gusts {r(ev['peak_gust_kn'])}" if ev["peak_gust_kn"] else "")
    top = f"{r(ev['top_model_kn'])} kn sustained" + (f", gusts {r(ev['top_model_gust_kn'])}"
                                                       if ev["top_model_gust_kn"] else "")
    n = cfg.get("gust_agree_count")
    who = f"at least {n} models show" if n else "most models show"
    levels = cfg.get("levels") or []
    if ev["level"] >= 2 and ev["level"] - 2 < len(levels):
        why = f"{who} gusts of {levels[ev['level'] - 2]['gust_kn']:g} kn or more"
    elif ev.get("low_only") and exposed_text(cfg):
        why = f"it meets the lower bar for the exposed side, {exposed_text(cfg)}"
    else:
        why = f"it meets {level_text(cfg).split(' (')[0]}"
    bullets = [
        f"What: {d} wind at the dock. Middle of the models: {mid}. Strongest model: {top}. "
        f"Plan for the strongest.",
        f"Level: {ev['level_name']}, because {why}.",
        f"Starts: {fmt_when(ev['start'], now)} (first hour the models agree on it).",
    ]
    if open_end:
        bullets.append(f"Peak and end: not known yet. The forecast only reaches {last} and the wind is still "
                       f"at briefing level then. Later briefings will fill this in.")
    else:
        bullets.append(f"Peaks: {fmt_when(ev['peak_time'], now)}.")
        bullets.append(f"Ends: {fmt_when(ev['end'], now)}, after about {ev['hours']} hours.")
    wave = ev["wave_ft"]
    if wave is not None:
        flag = " That is above your flag level." if wave >= cfg["wave_flag_ft"] else ""
        bullets.append(f"Waves in West Harbor: about {wave:.1f} ft {'in the hours forecast so far' if open_end else 'at the peak'}, estimated from wind and "
                       f"open water to the {d}.{flag}")
    agree = f"Model agreement: {len(over)} of {n_models} models reach briefing level"
    if under:
        agree += "; " + ", ".join(
            f"{m['name']} tops out at {r(m['peak_kn'])} kn" +
            (f", gusts {r(m['peak_gust_kn'])}" if m["peak_gust_kn"] is not None else "") for m in under)
    bullets.append(agree + ".")
    if sb > now:
        bullets.append(f"Have everything secured by {fmt_when(sb, now)}.")
    else:
        bullets.append("Onset is close: secure what you can now.")
    if len(an["events"]) > 1:
        others = [e for e in an["events"] if e is not ev]
        bullets.append("After that: " + "; ".join(
            f"another spell ({e['level_name'].lower()} level) {fmt_when(e['start'], now)} to "
            f"{fmt_when(e['end'], now)}, {gust_range(e) or 'peaking near ' + r(e['peak_kn']) + ' kn'}"
            for e in others) + ".")
    return head, bullets


# ============================================================================
# Graphic
# ============================================================================
def render_png(an: dict, cfg: dict, now: datetime, headline: str, tag: str = "",
               cur: Optional[dict] = None) -> Optional[bytes]:
    """The briefing chart. Drawn narrow and tall with large type, because it
    is mostly read on a phone, where the picture is only about 3.5 inches wide."""
    try:
        import io
        import textwrap
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib.patches import Rectangle
    except Exception as e:
        print(f"graphic skipped (matplotlib unavailable: {e})")
        return None

    NAVY, RED, MIST = "#071D49", "#C10016", "#C0CFD7"
    INK, MUTED, GRID, BG = "#14212b", "#5a6b78", "#e3e8ec", "#ffffff"
    WIND, GUST, BAND, WAVE = "#1a66ad", "#cf6310", "#d5e3ef", "#7fa8c9"
    F_BIG, F, F_SMALL = 12.5, 10.5, 9.5          # points, on a 4.6 inch wide picture
    times, thr, gthr = an["times"], cfg.get("wind_kn"), cfg.get("gust_kn")
    x = [(t - times[0]).total_seconds() / 3600 for t in times]
    span = x[-1] - x[0]
    num = lambda s: [float("nan") if v is None else v for v in s]

    head_lines = textwrap.wrap(headline, 50)[:3]
    h_head = 0.62 + 0.2 * len(head_lines)
    W, H = 4.6, h_head + 6.82
    fig = plt.figure(figsize=(W, H), dpi=220, facecolor=BG)
    L, R = 0.115, 0.965                            # left and right edges of the plots

    def box(top_in, height_in, left=L, right=R):
        return fig.add_axes([left, 1 - (top_in + height_in) / H, right - left, height_in / H])

    # ---- header band ----
    ax = box(0, h_head, 0, 1); ax.axis("off"); ax.set_xlim(0, 1); ax.set_ylim(0, h_head)
    ax.add_patch(Rectangle((0, 0), 1, h_head, color=NAVY))
    ax.add_patch(Rectangle((0, 0), 0.018, h_head, color=RED))
    ax.text(0.05, h_head - 0.27, "WFC STORM BRIEFING", color="#ffffff", fontsize=14.5, fontweight="bold", va="center")
    if tag:
        ax.text(0.965, h_head - 0.27, tag, color="#ffd9a8", fontsize=F_SMALL, fontweight="bold", va="center", ha="right")
    for i, ln in enumerate(head_lines):
        ax.text(0.05, h_head - 0.56 - 0.2 * i, ln, color="#dfe7ee", fontsize=F, va="center")

    # ---- wind ----
    top = h_head + 1.0
    ax = box(top, 3.3); ax.set_facecolor(BG)
    top_val = max([v for v in an["hi"] + an["gust"] if v is not None] + [(gthr or thr or 20) + 6])
    ymax = math.ceil((top_val + 5) / 5) * 5
    ax.set_xlim(x[0], x[-1]); ax.set_ylim(0, ymax)
    for ev in an["events"]:
        x0, x1 = x[ev["i0"]], min(x[ev["i1"]] + 1, x[-1])
        ax.axvspan(x0, x1, color="#fbe3e3", zorder=0)
        mid = (x0 + x1) / 2                        # keep the label inside the plot at either edge
        ha = "right" if mid > x[-1] - span * 0.16 else "left" if mid < x[0] + span * 0.16 else "center"
        at = x[-1] - span * 0.01 if ha == "right" else x[0] + span * 0.01 if ha == "left" else mid
        ax.text(at, ymax * 0.985, f"{str(ev.get('level_name') or 'storm').upper()}\n{fmt_when(ev['start'], now)}",
                color=RED, fontsize=F_SMALL, fontweight="bold", ha=ha, va="top", linespacing=1.15, zorder=9,
                bbox=dict(boxstyle="square,pad=0.1", fc="#fbe3e3", ec="none"))
    for y in range(10, int(ymax), 10):
        ax.axhline(y, color=GRID, lw=0.8, zorder=1)
    ax.fill_between(x, num(an["lo"]), num(an["hi"]), color=BAND, zorder=2, lw=0)
    ax.plot(x, num(an["gust"]), color=GUST, lw=2.0, ls=(0, (4, 2)), zorder=4)
    ax.plot(x, num(an["wind"]), color=WIND, lw=2.6, zorder=5)

    # level lines, labelled on whichever side of the chart is quieter
    third = max(len(x) // 3, 1)
    peak = lambda seg: max([v for s_ in (an["hi"], an["gust"]) for v in s_[seg] if v is not None] + [0])
    left_side = peak(slice(0, third)) <= peak(slice(len(x) - third, len(x)))
    lx, lha = (x[0] + span * 0.02, "left") if left_side else (x[-1] - span * 0.02, "right")
    name1 = cfg.get("level_name", "Briefing")
    lines = []
    if thr is not None:
        lines.append((thr, f"{name1}: {thr:g} kn sustained", INK, (0, (5, 3))))
    if gthr is not None:
        lines.append((gthr, f"{name1}: gusts {gthr:g} kn", INK, (0, (1.5, 2.5))))
    for Lv in cfg.get("levels") or []:             # the higher levels, where the chart reaches them
        if Lv.get("gust_kn") is not None and Lv["gust_kn"] < ymax - 2:
            lines.append((Lv["gust_kn"], f"{Lv.get('name', 'Level')}: gusts {Lv['gust_kn']:g} kn", RED, (0, (1.5, 2.5))))
    for yv, label, color, ls in lines:
        ax.axhline(yv, color=color, lw=1.0, ls=ls, zorder=3)
        ax.text(lx, yv + ymax * 0.008, label, color=color, fontsize=F_SMALL, ha=lha, va="bottom", zorder=6,
                bbox=dict(boxstyle="square,pad=0.12", fc=BG, ec="none", alpha=0.85))

    # what the dock station reads right now: markers on the left edge, words above the chart
    dock_text = ""
    if cur and not cur.get("error") and cur.get("wind_kn") is not None:
        ax.plot([x[0]], [cur["wind_kn"]], "o", ms=8, mfc=BG, mec=WIND, mew=2.2, zorder=7, clip_on=False)
        dock_text = f"Race dock now: {r(cur['wind_kn'])} kn"
        if cur.get("gust_kn") is not None:
            ax.plot([x[0]], [cur["gust_kn"]], "D", ms=7, mfc=BG, mec=GUST, mew=2.2, zorder=7, clip_on=False)
            dock_text += f", gusts {r(cur['gust_kn'])}"

    # time axis: a tick at each midnight and noon
    ticks, labels = [], []
    for xi, t in zip(x, times):
        if t.hour == 0:
            ax.axvline(xi, color=MIST, lw=1.1, zorder=1)
        if t.hour % 12 == 0 and x[0] + span * 0.03 < xi < x[-1] - span * 0.03:
            ticks.append(xi)
            labels.append(t.strftime("12 AM\n%a") if t.hour == 0 else "noon")
    ax.set_xticks(ticks); ax.set_xticklabels(labels, fontsize=F_SMALL, color=INK, linespacing=1.2)
    for lab in ax.get_xticklabels():
        if "\n" in lab.get_text():
            lab.set_fontweight("bold")
    yt = list(range(0, int(ymax) + 1, 10))
    ax.set_yticks(yt); ax.set_yticklabels([str(v) for v in yt], fontsize=F_SMALL, color=MUTED)
    ax.text(-0.105, 1.0, "kn", color=MUTED, fontsize=F_SMALL, transform=ax.transAxes, va="center")
    ax.tick_params(length=0, pad=5)
    for sp in ax.spines.values():
        sp.set_visible(False)
    # wind direction every 12 hours (the arrow points where the wind is going)
    aspect = (ymax / span) * ((R - L) * W / 3.3)   # data units of y per x, so arrows keep their angle
    for xi, t, d in zip(x, times, an["dir"]):
        if t.hour % 12 == 6 and d is not None and x[0] + span * 0.04 < xi < x[-1] - span * 0.04:
            to = math.radians((d + 180) % 360)
            half = span * 0.026
            dx, dy = math.sin(to) * half, math.cos(to) * half * aspect
            ax.annotate("", xy=(xi + dx, ymax * 0.105 + dy), xytext=(xi - dx, ymax * 0.105 - dy),
                        arrowprops=dict(arrowstyle="-|>", color=NAVY, lw=1.5, mutation_scale=11), zorder=6)
            ax.text(xi, ymax * 0.012, compass(d), color=NAVY, fontsize=F_SMALL - 1, ha="center", va="bottom", zorder=6)
    # title, dock reading and key above the chart
    fig.text(L, 1 - (h_head + 0.27) / H, "WIND IN WEST HARBOR", color=NAVY, fontsize=F_BIG, fontweight="bold", va="center")
    if dock_text:
        fig.text(L, 1 - (h_head + 0.52) / H, dock_text, color=INK, fontsize=F, fontweight="bold", va="center")
    ky = 1 - (h_head + 0.78) / H
    for kx, tx, color, lab, ls in ((L, 0.2, WIND, "sustained", "-"), (0.405, 0.49, GUST, "gusts", (0, (4, 2)))):
        fig.add_artist(plt.Line2D([kx, kx + 0.07], [ky, ky], color=color, lw=2.4, ls=ls))
        fig.text(tx, ky, lab, color=INK, fontsize=F_SMALL, va="center")
    fig.patches.append(Rectangle((0.62, ky - 0.005), 0.06, 0.01, color=BAND, transform=fig.transFigure))
    fig.text(0.695, ky, "range of models", color=INK, fontsize=F_SMALL, va="center")

    # ---- waves ----
    top2 = top + 3.3 + 1.0
    ax = box(top2, 0.9); ax.set_facecolor(BG)
    wv = num(an["wave"])
    wmax = max([v for v in an["wave"] if v is not None] + [cfg["wave_flag_ft"] + 0.5])
    wtop = math.ceil(wmax + 0.4)
    ax.set_xlim(x[0], x[-1]); ax.set_ylim(0, wtop)
    for ev in an["events"]:
        ax.axvspan(x[ev["i0"]], min(x[ev["i1"]] + 1, x[-1]), color="#fbe3e3", zorder=0)
    ax.fill_between(x, 0, wv, color=WAVE, zorder=2, lw=0)
    ax.axhline(cfg["wave_flag_ft"], color=INK, lw=1.0, ls=(0, (5, 3)), zorder=3)
    ax.text(lx, cfg["wave_flag_ft"] + wtop * 0.03, f"Flag level: {cfg['wave_flag_ft']:g} ft", color=INK,
            fontsize=F_SMALL, ha=lha, va="bottom")
    for xi, t in zip(x, times):
        if t.hour == 0:
            ax.axvline(xi, color=MIST, lw=1.1, zorder=1)
    ax.set_xticks(ticks); ax.set_xticklabels([l.split("\n")[-1] for l in labels], fontsize=F_SMALL, color=INK)
    for lab in ax.get_xticklabels():
        if lab.get_text() != "noon":
            lab.set_fontweight("bold")
    wt = list(range(0, int(wtop) + 1))
    ax.set_yticks(wt); ax.set_yticklabels([str(v) for v in wt], fontsize=F_SMALL, color=MUTED)
    ax.text(-0.105, 1.0, "ft", color=MUTED, fontsize=F_SMALL, transform=ax.transAxes, va="center")
    ax.tick_params(length=0, pad=5)
    for sp in ax.spines.values():
        sp.set_visible(False)
    fig.text(L, 1 - (top2 - 0.3) / H, "WAVES IN WEST HARBOR", color=NAVY, fontsize=F_BIG, fontweight="bold", va="center")
    fig.text(R, 1 - (top2 - 0.3) / H, "rough estimate", color=MUTED, fontsize=F_SMALL, va="center", ha="right")
    fig.text(L, 0.012, f"Forecast for the dock from {len(an['per_model'])} models. "
             f"Prepared {now.strftime('%a %b %-d, %-I:%M %p')}.", color=MUTED, fontsize=8.5, va="bottom")
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=BG)
    plt.close(fig)
    return buf.getvalue()


# ============================================================================
# Email body
# ============================================================================
def esc(s) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def build_email(headline, bullets, assets, an, cfg, now, has_image, note="") -> tuple:
    rows = [(m["name"], r(m["peak_kn"]), r(m["peak_gust_kn"]),
             f"{m['hours_over']} h" if m["hours_over"] else "none",
             fmt_when(m["first_over"], now) if m["first_over"] else "—") for m in an["per_model"]]
    text = headline + "\n\n" + "\n".join(f"  • {b}" for b in bullets)
    if assets:
        text += "\n\nSecure before it arrives:\n" + "\n".join(f"  [ ] {l}: {a}" for l, a in assets)
    text += "\n\nModel by model (peak sustained / peak gust / hours at briefing level / first hour):\n"
    text += "\n".join(f"  {n:<6} {p:>3} kn / {g:>3} kn / {h:>5} / {f}" for n, p, g, h, f in rows)
    if note:
        text += "\n\n" + note
    text += ("\n\nAutomated briefing from public forecast models for the WFC dock. It is a planning "
             "aid, not a forecaster: check the marine forecast before relying on it.")

    h = ['<div style="font-family:Arial,Helvetica,sans-serif;font-size:15px;color:#222;line-height:1.5;max-width:640px">',
         f'<p style="margin:0 0 10px;font-size:17px"><b>{esc(headline)}</b></p>',
         '<ul style="margin:0 0 14px;padding-left:20px">' + "".join(f"<li>{esc(b)}</li>" for b in bullets) + "</ul>"]
    if has_image:
        h.append('<img src="cid:conditions" width="460" alt="Forecast wind and estimated wave height in West Harbor" '
                 'style="display:block;width:100%;max-width:460px;height:auto;border:1px solid #ddd;border-radius:6px;margin:4px 0 10px">')
    if assets:
        h.append('<p style="margin:14px 0 2px;font-size:16px"><b>Secure before it arrives</b></p>' +
                 "".join('<div style="padding:9px 0 9px;border-top:1px solid #e3e8ec">'
                         f'<div style="font-weight:bold;margin:0 0 2px">{esc(l)}</div>'
                         f'<div style="color:#333">{esc(a)}</div></div>' for l, a in assets))
    cell = "padding:6px 6px;border-top:1px solid #e3e8ec"
    h.append('<p style="margin:16px 0 4px;font-size:16px"><b>Model by model</b></p>'
             '<table cellpadding="0" cellspacing="0" style="border-collapse:collapse;width:100%;font-size:14px">'
             '<tr style="color:#555;font-size:12px"><td style="padding:4px 6px 4px 0">Model</td>'
             '<td style="padding:4px 6px">Wind</td><td style="padding:4px 6px">Gust</td>'
             '<td style="padding:4px 6px">Hours over</td><td style="padding:4px 6px">From</td></tr>' +
             "".join(f'<tr><td style="{cell};padding-left:0"><b>{esc(n)}</b></td>'
                     f'<td style="{cell};white-space:nowrap">{esc(p)} kn</td>'
                     f'<td style="{cell};white-space:nowrap">{esc(g) + " kn" if g != "–" and g != "—" else "—"}</td>'
                     f'<td style="{cell}">{esc(hh)}</td>'
                     f'<td style="{cell}">{esc(f)}</td></tr>'
                     for n, p, g, hh, f in rows) + "</table>"
             '<p style="margin:4px 0 0;font-size:12px;color:#777">Peak sustained wind and peak gust in the '
             'forecast, hours at briefing level, and the first hour it gets there.</p>')
    if note:
        h.append(f'<p style="margin:12px 0 4px;padding:8px 10px;background:#fff4e5;border-left:4px solid #b87400;'
                 f'font-size:13px">{esc(note)}</p>')
    h.append('<p style="margin:14px 0 0;font-size:12px;color:#777;border-top:1px solid #eee;padding-top:8px">'
             'Automated briefing from public forecast models for the WFC dock. It is a planning aid, not a '
             'forecaster: check the marine forecast before relying on it.</p></div>')
    return text, "".join(h)


# ============================================================================
# Fetching
# ============================================================================
def _col(hourly: dict, base: str) -> list:
    if isinstance(hourly.get(base), list):
        return hourly[base]
    for k, v in hourly.items():
        if k.startswith(base + "_") and isinstance(v, list):
            return v
    return []


def fetch_models(raw_site: dict, cfg: dict, now: datetime) -> tuple:
    """(times, {name: series}, [(name, why failed), ...])"""
    import requests
    tz = ZoneInfo(raw_site["timezone"])
    start = now.replace(minute=0, second=0, microsecond=0)
    times = [start + timedelta(hours=i) for i in range(int(cfg["horizon_hours"]) + 1)]
    index = {t.strftime("%Y-%m-%dT%H:%M"): i for i, t in enumerate(times)}
    days = min(16, int(cfg["horizon_hours"]) // 24 + 2)
    models, failed = {}, []
    for m in cfg["models"]:
        params = {"latitude": raw_site["location"]["lat"], "longitude": raw_site["location"]["lon"],
                  "hourly": "wind_speed_10m,wind_gusts_10m,wind_direction_10m",
                  "wind_speed_unit": "kn", "timezone": raw_site["timezone"],
                  "forecast_days": days, "models": m["id"]}
        try:
            resp = None
            for attempt in (1, 2):
                try:
                    resp = requests.get(OPEN_METEO, params=params, timeout=25,
                                        headers={"User-Agent": "WFC-weather-monitor briefing"})
                    if resp.status_code < 500:
                        break
                except requests.RequestException:
                    if attempt == 2:
                        raise
                time.sleep(3)
            if resp.status_code != 200:
                reason = ""
                try:
                    reason = (resp.json() or {}).get("reason", "")
                except Exception:
                    pass
                raise RuntimeError(f"HTTP {resp.status_code} {reason}".strip())
            hourly = (resp.json() or {}).get("hourly") or {}
            ts = hourly.get("time") or []
            w, g, d = _col(hourly, "wind_speed_10m"), _col(hourly, "wind_gusts_10m"), _col(hourly, "wind_direction_10m")
            series = {"wind": [None] * len(times), "gust": [None] * len(times), "dir": [None] * len(times)}
            for j, stamp in enumerate(ts):
                i = index.get(stamp)
                if i is None:
                    continue
                series["wind"][i] = w[j] if j < len(w) else None
                series["gust"][i] = g[j] if j < len(g) else None
                series["dir"][i] = d[j] if j < len(d) else None
            if not any(v is not None for v in series["wind"]):
                raise RuntimeError("no wind values in the forecast window")
            models[m["name"]] = series
        except Exception as e:
            failed.append((m["name"], f"{type(e).__name__}: {e}"[:140]))
            print(f"briefing: model {m['name']} unavailable: {e}")
    return times, models, failed


# ============================================================================
# Backtest: how often would this rule have fired?
# ============================================================================
def fetch_history(raw_site: dict, cfg: dict, days: int, today: datetime) -> tuple:
    """Hourly model data for the past `days` days from Open-Meteo's archive of
    past forecasts. (times, {name: series}, [(name, why), ...])"""
    import requests
    tz = ZoneInfo(raw_site["timezone"])
    end = (today - timedelta(days=1)).date()
    start = end - timedelta(days=days - 1)
    first = datetime(start.year, start.month, start.day, tzinfo=tz)
    times = [first + timedelta(hours=i) for i in range(days * 24)]
    index = {t.strftime("%Y-%m-%dT%H:%M"): i for i, t in enumerate(times)}
    models, failed = {}, []
    for m in cfg["models"]:
        params = {"latitude": raw_site["location"]["lat"], "longitude": raw_site["location"]["lon"],
                  "hourly": "wind_speed_10m,wind_gusts_10m,wind_direction_10m",
                  "wind_speed_unit": "kn", "timezone": raw_site["timezone"],
                  "start_date": start.isoformat(), "end_date": end.isoformat(), "models": m["id"]}
        try:
            resp = requests.get(OPEN_METEO_PAST, params=params, timeout=90,
                                headers={"User-Agent": "WFC-weather-monitor briefing"})
            if resp.status_code != 200:
                reason = ""
                try:
                    reason = (resp.json() or {}).get("reason", "")
                except Exception:
                    pass
                raise RuntimeError(f"HTTP {resp.status_code} {reason}".strip())
            hourly = (resp.json() or {}).get("hourly") or {}
            ts = hourly.get("time") or []
            w, g, d = _col(hourly, "wind_speed_10m"), _col(hourly, "wind_gusts_10m"), _col(hourly, "wind_direction_10m")
            series = {"wind": [None] * len(times), "gust": [None] * len(times), "dir": [None] * len(times)}
            for j, stamp in enumerate(ts):
                i = index.get(stamp)
                if i is None:
                    continue
                series["wind"][i] = w[j] if j < len(w) else None
                series["gust"][i] = g[j] if j < len(g) else None
                series["dir"][i] = d[j] if j < len(d) else None
            have = sum(1 for v in series["wind"] if v is not None)
            if have < 24:
                raise RuntimeError("no archived data for this model")
            models[m["name"]] = series
            print(f"  {m['name']:<6} {have / 24:.0f} days of data")
        except Exception as e:
            failed.append((m["name"], f"{type(e).__name__}: {e}"[:140]))
            print(f"  {m['name']:<6} unavailable ({e})")
    return times, models, failed


def runs(flags: list, min_hours: int, gap: int) -> list:
    """[(first index, last index), ...] for runs of True at least min_hours
    long, after merging runs separated by `gap` hours or less."""
    out, start = [], None
    for i in range(len(flags) + 1):
        on = i < len(flags) and flags[i]
        if on and start is None:
            start = i
        if not on and start is not None:
            out.append([start, i - 1]); start = None
    out = [r_ for r_ in out if r_[1] - r_[0] + 1 >= min_hours]
    merged = []
    for a, b in out:
        if merged and a - merged[-1][1] - 1 <= gap:
            merged[-1][1] = b
        else:
            merged.append([a, b])
    return [tuple(m) for m in merged]


def backtest(raw_site: dict, cfg: dict, now: datetime, days: int = 365) -> int:
    print(f"Backtest: the past {days} days at the WFC dock, hour by hour.\n"
          f"A storm = at least {cfg['min_hours']} hours where {cfg['agree_fraction']:.0%} or more of the "
          f"models are at or above the level. Storms less than a day apart count as one.\n")
    print("Models:")
    times, models, failed = fetch_history(raw_site, cfg, days, now)
    if len(models) < cfg["min_models"]:
        print("\nNot enough models answered to run the backtest.")
        return 1
    months = days / 30.44
    DAY = 24

    def storms_for(wind_kn, gust_kn):
        c = dict(cfg, wind_kn=wind_kn, gust_kn=gust_kn, merge_gap_hours=0, min_hours=1,
                 exposed=None, levels=[])
        a = analyze(times, models, c)
        return a, runs(a["agree"], cfg["min_hours"], DAY)

    print("\nSUSTAINED WIND only. Target: one or two storms a month.")
    print(f"  {'Level':>8}  {'Storms':>7}  {'Per month':>10}")
    for level in (10, 12, 14, 16, 18, 20, 22, 24, 26):
        _, st = storms_for(level, None)
        print(f"  {level:>5} kn  {len(st):>7}  {len(st) / months:>10.1f}")

    print("\nGUSTS only:")
    print(f"  {'Level':>8}  {'Storms':>7}  {'Per month':>10}")
    by_gust = {}
    for level in (22, 24, 26, 28, 30, 32, 34, 36, 40):
        a, st = storms_for(None, level)
        by_gust[level] = (a, st)
        print(f"  {level:>5} kn  {len(st):>7}  {len(st) / months:>10.1f}")

    # The rule exactly as the settings file has it: exposed directions, levels and all.
    full = analyze(times, models, cfg)
    storms = []
    for e in full["events"]:
        if storms and e["start"] - storms[-1]["end"] < timedelta(hours=DAY):
            s_ = storms[-1]                      # less than a day apart: one storm
            s_["end"], s_["i1"] = e["end"], e["i1"]
            s_["level"] = max(s_["level"], e["level"])
            s_["low_only"] = s_["low_only"] and e["low_only"]
        else:
            storms.append(dict(e))
    names = level_names(cfg)
    print(f"\nTHE RULE AS SET ({level_text(cfg)}): {len(storms)} storms, {len(storms) / months:.1f} a month")
    for k in range(1, len(names)):
        cnt = sum(1 for s_ in storms if s_["level"] == k)
        print(f"  {names[k]:<8} {cnt:>3}  ({cnt / months:.1f} a month)")
    low = sum(1 for s_ in storms if s_["low_only"])
    if exposed_text(cfg):
        print(f"  {low} of the {len(storms)} count only because of the lower bar for the exposed side.")
    print("\nEvery storm under the rule as set (middle of the models / strongest model):")
    for s_ in storms:
        idx = range(s_["i0"], s_["i1"] + 1)
        pk = max(idx, key=lambda i: full["gust"][i] or 0)
        gmid = max((full["gust"][i] or 0) for i in idx)
        gtop = max(max((m["gust"][i] or 0) for m in models.values()) for i in idx)
        wmid = max((full["wind"][i] or 0) for i in idx)
        print(f"  {s_['start']:%a %b %d %Y}  {names[s_['level']]:<6} {(s_['end'] - s_['start']).total_seconds() / 3600:>3.0f} h  "
              f"{r(wmid)} kn sustained, gusts {r(gmid)} / {r(gtop)} kn, {compass(full['dir'][pk])}"
              + ("   <- exposed-side bar only" if s_["low_only"] else ""))
    if not storms:
        print("  none")

    an, mine = storms_for(cfg.get("wind_kn"), cfg.get("gust_kn"))
    print(f"\nBASE LEVEL ONLY, without the exposed-side bar or the higher levels: "
          f"{len(mine)} storms, {len(mine) / months:.1f} a month")

    def describe(a, b):
        idx = range(a, b + 1)
        pk = max(idx, key=lambda i: an["wind"][i] or 0)
        gust = max((an["gust"][i] or 0) for i in idx)
        return (f"  {times[a]:%a %b %d %Y}  {b - a + 1:>3} h  peak {r(an['wind'][pk])} kn sustained, "
                f"gusts {r(gust)} kn, {compass(an['dir'][pk])}")

    print("\nEvery storm at the base level only:")
    for a, b in mine:
        print(describe(a, b))
    if not mine:
        print("  none")
    for level in (30, 26):
        st = by_gust[level][1]
        print(f"\nEvery storm at gusts {level}+ kn ({len(st)}):")
        for a, b in st:
            print(describe(a, b))

    print("\nThe 20 windiest days in the period (model consensus), to compare with what you remember:")
    best = {}
    for i, t in enumerate(times):
        k = t.date()
        w, g = an["wind"][i], an["gust"][i]
        cur_w, cur_g, cur_i = best.get(k, (0, 0, i))
        if w is not None and w > cur_w:
            cur_w, cur_i = w, i
        if g is not None and g > cur_g:
            cur_g = g
        best[k] = (cur_w, cur_g, cur_i)
    for k, (w, g, i) in sorted(best.items(), key=lambda kv: -kv[1][1])[:20]:
        print(f"  {times[i]:%a %b %d %Y}  {r(w)} kn sustained, gusts {r(g)} kn, {compass(an['dir'][i])}")
    if failed:
        print("\nModels with no archive: " + ", ".join(n for n, _ in failed))
    return 0


# ============================================================================
# State (the "briefing" key of state.json)
# ============================================================================
def read_bstate() -> dict:
    try:
        raw = json.loads(STATE_FILE.read_text())
        b = raw.get("briefing")
        return b if isinstance(b, dict) else {}
    except Exception:
        return {}


def write_bstate(b: dict) -> None:
    try:
        raw = json.loads(STATE_FILE.read_text())
        if not isinstance(raw, dict):
            raw = {}
    except Exception:
        raw = {}
    raw["briefing"] = b
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(raw, indent=2) + "\n")
    os.replace(tmp, STATE_FILE)


def current_slot(now: datetime, check_hours: list) -> Optional[str]:
    past = [h for h in sorted(check_hours) if h <= now.hour]
    return f"{now:%Y-%m-%d}-{past[-1]:02d}" if past else None


def is_due(now: datetime, cfg: dict, b: dict) -> bool:
    slot = current_slot(now, cfg["check_hours"])
    return slot is not None and b.get("slot") != slot


# ============================================================================
# Entry points
# ============================================================================
def current_dock(raw_site: dict) -> Optional[dict]:
    """The WFC dock Tempest's reading right now, or {"error": why}. None when
    the site has no Tempest. Never raises: the briefing goes out regardless."""
    src = next((s_ for s_ in raw_site.get("observation_sources", [])
                if s_.get("type") == "tempest" and s_.get("enabled", True) is not False
                and s_.get("station_id")), None)
    if src is None:
        return None
    try:
        import tempest
        t = tempest.fetch_tempest(src["station_id"], auth=src.get("auth", "token"))
        age = (time.time() - t["observed_epoch"]) / 60
        if age > 30:
            return {"error": f"last reading {age:.0f} min old"}
        return {"wind_kn": t["wind_kn"], "gust_kn": t.get("gust_kn"),
                "dir": None if src.get("ignore_direction") else t.get("wind_dir_deg"),
                "age_min": max(age, 0)}
    except Exception as e:
        return {"error": str(e)[:120] or type(e).__name__}


def send(subject, text, html, png) -> Optional[bool]:
    import monitor
    to = (os.environ.get("BRIEFING_TO") or "").strip()
    if to:
        os.environ["EMAIL_TO"] = to
    return monitor.send_email(subject, text, html, png)


def clock(tz) -> datetime:
    return datetime.now(tz)


# ============================================================================
# NWS alerts
# ============================================================================
def _alert_key(props: dict) -> str:
    """One name for an alert through all its updates: office, phenomenon,
    significance and event number from its VTEC code (KOKX.HW.W.0003).
    Falls back to the event name and the hour it starts."""
    import re
    for v in ((props.get("parameters") or {}).get("VTEC") or []):
        m = re.search(r"/\w\.\w{3}\.(\w{4})\.(\w{2})\.(\w)\.(\d{4})\.", str(v))
        if m:
            return ".".join(m.groups())
    return f"{props.get('event')}|{str(props.get('onset') or props.get('effective') or '')[:13]}"


def parse_alerts(features: list, cfg: dict, tz) -> list:
    """NWS alert features -> [{event, key, trigger, show, rank, onset, ends}],
    one per alert. trigger = starts a briefing; show = worth listing in the
    email; rank = 1 for a watch, 2 for a warning. No network: tested offline."""
    trig = {str(t).lower() for t in cfg.get("nws_triggers") or []}
    words = [str(w).lower() for w in cfg.get("nws_show_words") or []]
    out, seen = [], set()
    for feat in features or []:
        p = (feat or {}).get("properties") or {}
        ev = p.get("event")
        if not ev or str(p.get("status") or "Actual") != "Actual":      # skip NWS tests and exercises
            continue
        key = _alert_key(p)
        if key in seen:
            continue
        seen.add(key)

        def when(*fields):
            for f in fields:
                try:
                    return datetime.fromisoformat(p[f]).astimezone(tz)
                except Exception:
                    continue
            return None

        low = ev.lower()
        out.append({"event": ev, "key": key, "trigger": low in trig,
                    "show": any(w in low for w in words),
                    "rank": 2 if "warning" in low else 1,
                    "onset": when("onset", "effective", "sent"), "ends": when("ends", "expires")})
    return out


def fetch_nws(raw_site: dict, cfg: dict) -> tuple:
    """(alerts, complete): active NWS alerts for the dock and its marine
    zone(s). complete is False when a query failed, so what is missing is
    never read as 'no alerts'. Never raises."""
    try:
        import requests
        tz = ZoneInfo(raw_site["timezone"])
        loc = raw_site["location"]
        queries = [{"point": f"{loc['lat']},{loc['lon']}"}]
        queries += [{"zone": z} for z in raw_site.get("nws_marine_zones") or []]
    except Exception as e:
        print(f"briefing: NWS alerts not checked ({type(e).__name__}: {e})")
        return [], False
    feats, complete = [], True
    for q in queries:
        for attempt in (1, 2):
            try:
                resp = requests.get(NWS_ALERTS, params=q, timeout=12,
                                    headers={"User-Agent": NWS_USER_AGENT, "Accept": "application/geo+json"})
                if resp.status_code != 200:
                    raise RuntimeError(f"HTTP {resp.status_code}")
                feats += (resp.json() or {}).get("features") or []
                break
            except Exception as e:
                if attempt == 2:
                    complete = False
                    print(f"briefing: NWS alerts query {q} failed ({type(e).__name__}: {e})"[:200])
                else:
                    time.sleep(2)
    try:
        return parse_alerts(feats, cfg, tz), complete
    except Exception as e:                       # an odd payload must never stop the model check
        print(f"briefing: NWS alerts unreadable ({type(e).__name__}: {e})"[:200])
        return [], False


def nws_lines(alerts: list, now: datetime) -> list:
    """Bullets naming what NWS has out: trigger alerts with their times, then
    the other wind and marine alerts by name."""
    out = []
    for a in sorted((a for a in alerts if a["trigger"]), key=lambda a: -a["rank"]):
        if a["onset"] and a["onset"] > now:
            span = f"from {fmt_when(a['onset'], now)}" + (f" to {fmt_when(a['ends'], now)}" if a["ends"] else "")
        else:
            span = "in effect now" + (f", until {fmt_when(a['ends'], now)}" if a["ends"] else "")
        out.append(f"National Weather Service: {a['event']} {span}.")
    other = sorted({a["event"] for a in alerts if a["show"] and not a["trigger"]})
    if other:
        out.append("Also out from the National Weather Service: " + ", ".join(other) + ".")
    return out


def nws_window_event(sig: Optional[dict], an: dict) -> Optional[dict]:
    """The hours of the forecast that fall inside an NWS-only storm's window,
    so the asset list can still be worked out for them."""
    s, e = (_t(sig.get("start")), _t(sig.get("end"))) if sig else (None, None)
    if s is None or e is None:
        return None
    idx = [i for i, t in enumerate(an["times"]) if s <= t < e]
    return {"i0": idx[0], "i1": idx[-1]} if idx else None


# ============================================================================
# The decision: what, if anything, to send
# ============================================================================
def chart_from_log(log_path: str, out_path: str) -> int:
    """Redraw the chart from the BRIEFING_JSON line of a --print run's log."""
    text = Path(log_path).read_text(errors="replace")
    line = [ln for ln in text.splitlines() if "BRIEFING_JSON " in ln][-1]
    d = json.loads(line[line.index("BRIEFING_JSON ") + 14:])
    _, cfg = load_config()
    an = {k: d[k] for k in ("wind", "gust", "lo", "hi", "dir", "wave")}
    an["times"] = [datetime.fromisoformat(t) for t in d["times"]]
    an["events"] = [dict(e, start=datetime.fromisoformat(e["start"])) for e in d["events"]]
    an["per_model"] = [None] * d["models"]
    png = render_png(an, cfg, datetime.fromisoformat(d["now"]), d["headline"], "", d.get("cur"))
    if not png:
        return 1
    Path(out_path).write_bytes(png)
    print(f"wrote {out_path}")
    return 0


def main(argv: list) -> int:
    if argv[:1] == ["--chart-from-log"]:
        return chart_from_log(argv[1], argv[2])
    raw_site, cfg = load_config()
    tz = ZoneInfo(raw_site["timezone"])
    now = clock(tz)
    tag = raw_site.get("short_name", "WFC")
    mode = next((a for a in argv if a in ("--due", "--auto", "--preview", "--print", "--backtest")), "--print")
    b = read_bstate()

    if mode == "--backtest":
        return backtest(raw_site, cfg, now)

    slot_due = is_due(now, cfg, b)
    if mode == "--due" and slot_due:
        return 0

    # NWS: a trigger alert we have not dealt with yet makes a run due at any hour.
    alerts, nws_complete = fetch_nws(raw_site, cfg)
    trig = [a for a in alerts if a["trigger"]]
    ack = [k for k in (b.get("nws_ack") or []) if isinstance(k, str)]
    new_trig = [a for a in trig if a["key"] not in ack]
    if mode == "--due":
        return 0 if new_trig else 1
    if mode == "--auto" and not slot_due and not new_trig:
        print("briefing: not due")
        return 0
    if new_trig:
        print("briefing: new NWS alert: " + ", ".join(a["event"] for a in new_trig))

    prev = b.get("sent") if isinstance(b.get("sent"), dict) else None
    rank = max((a["rank"] for a in trig), default=0)
    top_alert = max(trig, key=lambda a: a["rank"])["event"] if trig else None
    slot = current_slot(now, cfg["check_hours"])

    def acknowledge():
        """Every trigger alert on file is now dealt with; forget the ended ones."""
        keep = [k for k in ack if not nws_complete or k in {a["key"] for a in trig}]
        b["nws_ack"] = sorted(set(keep) | {a["key"] for a in trig})
        b["nws_tries"] = 0

    times, models, failed = fetch_models(raw_site, cfg, now)
    if len(models) < cfg["min_models"]:
        print(f"briefing: only {len(models)} model(s) answered; cannot judge agreement")
        if mode != "--auto":
            return 1
        if slot_due:
            tries = b.get("tries", 0) + 1 if b.get("try_slot") == slot else 1
            b.update(try_slot=slot, tries=tries)
            if tries >= 3:
                b["slot"] = slot                     # give up on this slot
        if new_trig:
            # An NWS alert must not wait on a model outage: after three failed
            # runs, send what NWS says by itself.
            b["nws_tries"] = int(b.get("nws_tries") or 0) + 1
            sig = nws_signature(trig)
            if b["nws_tries"] >= 3 and sig is not None:
                lines = nws_lines(alerts, now)
                head = f"NWS {top_alert} for the WFC area"
                why = ("The forecast models could not be reached, so this briefing has no wind forecast "
                       "or chart. Check the marine forecast.")
                text = head + "\n\n" + "\n".join(f"  • {l}" for l in lines) + "\n\n" + why
                html = (f'<div style="font-family:Arial,Helvetica,sans-serif;font-size:15px;color:#222;'
                        f'line-height:1.5;max-width:640px"><p><b>{esc(head)}</b></p><ul>' +
                        "".join(f"<li>{esc(l)}</li>" for l in lines) + f"</ul><p>{esc(why)}</p></div>")
                if send(f"⚠️ {tag} storm briefing — NWS {top_alert}", text, html, None) is True:
                    if same_storm(prev, sig):
                        prev["nws_rank"] = max(rank, int(prev.get("nws_rank") or 0))
                        b["sent"] = prev
                    else:
                        b["sent"] = dict(sig, updates=0, nws_rank=rank, cur_start=sig["start"],
                                         daybefore=in_daybefore_window(_t(sig["start"]), now, cfg, 6))
                    acknowledge()
        write_bstate(b)
        return 1

    an = analyze(times, models, cfg)
    headline, bullets = build_bullets(an, cfg, now)
    ev = an["main"]
    sig = event_signature(ev) or nws_signature(trig)
    cs = _t(sig["start"]) if sig else None
    if ev is None and sig is not None:               # a storm known only from the NWS alert
        headline = (f"NWS {top_alert} for the WFC area, {fmt_when(cs, now)} to "
                    f"{fmt_when(_t(sig['end']), now)}. The models do not agree on storm-level wind at the dock yet")
    cur = current_dock(raw_site)
    lead = ([current_line(cur, an)] if cur else []) + nws_lines(alerts, now)
    bullets = lead + bullets
    span = ev or nws_window_event(sig, an)
    assets = assets_to_secure(span, an, cfg) if span else []
    notes = []
    if failed:
        notes.append("Models that did not answer this run: " + ", ".join(n for n, _ in failed) + ".")
    if not nws_complete:
        notes.append("National Weather Service alerts could not be fully checked this run.")
    note = " ".join(notes)
    print(headline)
    for line in bullets:
        print("  •", line)
    for m in an["per_model"]:
        print(f"  {m['name']:<6} peak {r(m['peak_kn'])} kn, gust {r(m['peak_gust_kn'])} kn, "
              f"{m['hours_over']} h at briefing level")
    for label, action in assets:
        print(f"  [ ] {label}: {action}")
    if note:
        print("  NOTE:", note)
    if mode == "--print":
        # No email. Save the chart beside the script so it can be picked up
        # (the preview workflow uploads it as a run artifact).
        png = render_png(an, cfg, now, headline, "", cur)
        if png:
            Path("briefing.png").write_bytes(png)
            print("chart saved to briefing.png")
        r1 = lambda seq: [None if v is None else round(v, 1) for v in seq]
        print("BRIEFING_JSON " + json.dumps({
            "now": now.isoformat(timespec="minutes"), "headline": headline, "cur": cur,
            "times": [t.isoformat(timespec="minutes") for t in an["times"]],
            **{k: r1(an[k]) for k in ("wind", "gust", "lo", "hi", "dir", "wave")},
            "events": [{"i0": e["i0"], "i1": e["i1"], "level_name": e.get("level_name"),
                        "start": e["start"].isoformat(timespec="minutes")} for e in an["events"]],
            "models": len(an["per_model"])}, separators=(",", ":")))
        return 0

    if mode == "--preview":
        png = render_png(an, cfg, now, headline, "PREVIEW", cur)
        if png:
            Path("briefing.png").write_bytes(png)
        text, html = build_email("PREVIEW (manual test). " + headline, bullets, assets, an, cfg, now,
                                 png is not None, note)
        ok = send(f"🧪 {tag} storm briefing (preview) — {now:%a %-I:%M %p}", text, html, png)
        return 0 if ok is True else 1

    # --auto
    in_window = in_daybefore_window(cs, now, cfg)
    # Any email sent this close to the start does the day-before briefing's job,
    # so a second one is not sent a few hours later.
    covers_daybefore = in_daybefore_window(cs, now, cfg, slack_hours=6)
    if ev is not None:
        what = f"{ev['level_name']}, {compass(ev['dir'])} wind from {fmt_when(ev['start'], now)}"
        what += f", {gust_range(ev)}" if gust_range(ev) else ""
    elif sig is not None:
        what = f"NWS {top_alert} from {fmt_when(cs, now)}"

    def deliver(kind: str, reasons: list) -> bool:
        word = {"new": "", "update": "UPDATE", "daybefore": "DAY BEFORE"}[kind]
        body = list(bullets)
        if reasons:
            body.insert(0, "Why you are getting this: " + "; ".join(reasons) + ".")
        png = render_png(an, cfg, now, headline, word, cur)
        text, html = build_email(headline, body, assets, an, cfg, now, png is not None, note)
        return send(f"⚠️ {tag} storm briefing — {word + ': ' if word else ''}{what}", text, html, png) is True

    if sig is not None and not same_storm(prev, sig):
        # A storm we have not briefed: the first notice.
        if not deliver("new", []):
            print("briefing: email not sent; will retry on the next run")
            return 1
        b["sent"] = dict(sig, updates=0, nws_rank=rank, daybefore=covers_daybefore, cur_start=sig["start"])
        write_bstate(b)
    elif sig is not None:
        # The storm already briefed. Email again only for a reason, and never once it has started.
        arrived = cs is not None and now >= cs
        reasons, kind, daybefore_now = [], "update", False
        if not arrived:
            reasons = update_reasons(prev, sig, cfg)
            if rank > int(prev.get("nws_rank") or 0):
                reasons.append(f"the National Weather Service has issued a {top_alert}")
            daybefore_now = slot_due and in_window and not prev.get("daybefore")
            if daybefore_now:
                kind = "update" if reasons else "daybefore"
                reasons.append("this is the day-before briefing, built on the newest model runs")
        if reasons and (daybefore_now or int(prev.get("updates") or 0) < cfg["max_updates"]):
            if not deliver(kind, reasons):
                print("briefing: update not sent; will retry on the next run")
                return 1
            prev = dict(prev, start=sig["start"], end=max(prev.get("end", ""), sig["end"]),
                        peak=max(int(prev.get("peak") or 0), sig["peak"]),
                        gust=max(int(prev.get("gust") or 0), sig["gust"]),
                        level=max(int(prev.get("level", 1)), sig["level"]),
                        nws_rank=max(rank, int(prev.get("nws_rank") or 0)),
                        updates=int(prev.get("updates") or 0) + 1,
                        daybefore=bool(prev.get("daybefore")) or covers_daybefore, cur_start=sig["start"])
        else:
            # same storm, nothing new enough: stay quiet, but keep tracking its window
            prev["end"] = max(prev.get("end", ""), sig["end"])
            prev["cur_start"] = sig["start"]
            print("briefing: this storm has already been briefed; nothing sent")
        b["sent"] = prev
        write_bstate(b)
    elif prev is not None:
        p_start, p_end = _t(prev.get("cur_start") or prev.get("start")), _t(prev.get("end"))
        holdouts = [m["name"] for m in an["per_model"] if m["hours_over"] >= 1]
        if p_start is not None and now < p_start and len(holdouts) >= int(cfg.get("standdown_keep_models", 2)):
            # The models no longer AGREE on it (usually they differ on timing), but
            # some still reach briefing level. That is not an all-clear: say nothing,
            # except that the promised day-before briefing still goes out, saying so.
            if slot_due and in_daybefore_window(p_start, now, cfg) and not prev.get("daybefore"):
                why = (f"Why you are getting this: this is the day-before briefing for the wind expected "
                       f"{fmt_when(p_start, now)}. The models no longer agree on it, but {len(holdouts)} of "
                       f"{len(an['per_model'])} still reach briefing level ({', '.join(holdouts)}), so treat it "
                       f"as possible. The secure list from the first briefing still applies if you want to be safe.")
                png = render_png(an, cfg, now, headline, "DAY BEFORE", cur)
                text, html = build_email(f"Models now split on the wind expected {fmt_when(p_start, now)}. " + headline,
                                         [why] + list(bullets), [], an, cfg, now, png is not None, note)
                if send(f"⚠️ {tag} storm briefing — DAY BEFORE: models now split on {fmt_when(p_start, now)} wind",
                        text, html, png) is not True:
                    print("briefing: day-before email not sent; will retry on the next run")
                    return 1
                prev["daybefore"] = True
            else:
                print(f"briefing: no longer agreed, but {len(holdouts)} models still show it; holding, no stand-down")
            b["sent"] = prev
        elif p_start is not None and now < p_start:
            # briefed, and it has dropped out of the forecast before arriving
            png = render_png(an, cfg, now, headline, "STAND DOWN", cur)
            text, html = build_email("Stand down: the storm briefed earlier is no longer expected. " + headline,
                                     bullets, [], an, cfg, now, png is not None, note)
            if send(f"✅ {tag} storm briefing — stand down, storm no longer expected",
                    text, html, png) is not True:
                return 1
            b["sent"] = None
        elif p_end is None or now > p_end + timedelta(hours=12):
            b["sent"] = None                       # the storm has come and gone
            print("briefing: earlier storm has passed; cleared")
        else:
            print("briefing: earlier storm under way or just ended; nothing sent")
    else:
        print("briefing: nothing agreed; no email")
    acknowledge()
    if slot_due:
        b.update(slot=slot, try_slot=None, tries=0)
    write_bstate(b)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
