"""
outlook.py — the trend outlook for the WFC weather monitor.

A few plain lines for the manager heads-up and the alert emails that answer
"which way is this heading?" It reads three things:

  1. WIND TREND   the last hour of readings from the stations that keep a
                  history (the WFC dock Tempest, minute by minute, and
                  Sagamore YC through Weather Underground, every 5 minutes):
                  building, easing or steady, and any swing in direction.
  2. PRESSURE     the change over the last 3 hours. A fast fall usually means
                  stronger wind is on the way.
  3. FORECAST     the primary model's next few hours, hour by hour, judged
                  against each activity's HALT and resume lines. If the
                  stations read above or below what the model has for right
                  now, the forecast is shifted by that difference first (the
                  shift fades out over the window).

IT NEVER CHANGES A CALL. HALT and CLEAR are still made only from live
readings and the current forecast in monitor.py. The outlook is extra lines
in the email, nothing more, and if any part of it cannot be worked out that
part is simply left out. Nothing in here can stop an alert going out.

Settings live under "outlook" in sites/wfc.json.

The analysis functions are pure (no network, no clock), so they are tested
offline. Fetching is done by the callers passed in from monitor.py.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import Callable, Optional

DEFAULTS = {
    "enabled": True,
    "hours": 6,                    # how far ahead the forecast part looks
    "wind_stations": ["wfc_tempest", "sagamore_wu"],
    "pressure_stations": ["sagamore_wu", "wfc_tempest"],   # first with usable data wins
    "trend_wind_kn": 3,            # change in sustained wind over the hour that counts
    "trend_gust_kn": 5,            # change in gusts over the hour that counts
    "shift_deg": 30,               # swing in direction worth a line
    "pressure_change_mb": 1.0,     # 3-hour change that counts as rising or falling
    "pressure_fast_mb": 3.5,       # 3-hour change that counts as fast
    "bias_max_kn": 8,              # most the forecast is shifted to match the stations
}

COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
           "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
MB_PLAUSIBLE = (870.0, 1085.0)     # outside this a barometer is broken, not reading weather


def compass(d) -> str:
    return "—" if d is None else COMPASS[round((d % 360) / 22.5) % 16]


def settings(raw_site: dict) -> dict:
    cfg = dict(DEFAULTS)
    cfg.update((raw_site or {}).get("outlook") or {})
    return cfg


# ============================================================================
# Small maths helpers
# ============================================================================
def _mean(vals: list) -> Optional[float]:
    vals = [v for v in vals if v is not None]
    return sum(vals) / len(vals) if vals else None


def _circ_mean(pairs: list) -> Optional[float]:
    """Mean direction of [(degrees, weight), ...]; None when it cancels out."""
    pairs = [(d, w) for d, w in pairs if d is not None and w]
    if not pairs:
        return None
    x = sum(w * math.sin(math.radians(d)) for d, w in pairs)
    y = sum(w * math.cos(math.radians(d)) for d, w in pairs)
    if abs(x) < 1e-9 and abs(y) < 1e-9:
        return None
    return math.degrees(math.atan2(x, y)) % 360


def _turn(a: float, b: float) -> float:
    """Signed degrees from direction a to direction b (+ clockwise)."""
    return (b - a + 180) % 360 - 180


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


# ============================================================================
# 1. Wind trend over the last hour
# ============================================================================
def station_trend(rows: list, now_epoch: float) -> Optional[dict]:
    """One station's change over the last hour.

    rows: [{"epoch", "wind_kn", "gust_kn", "dir"}, ...] in any order.
    Compares the last 20 minutes with the 20 minutes around an hour ago
    (50 to 75 min back). None when either window is empty."""
    late = [r for r in rows if 0 <= now_epoch - r["epoch"] <= 20 * 60]
    early = [r for r in rows if 50 * 60 <= now_epoch - r["epoch"] <= 75 * 60]
    w_late, w_early = _mean([r.get("wind_kn") for r in late]), _mean([r.get("wind_kn") for r in early])
    if w_late is None or w_early is None:
        return None
    g_late = [r["gust_kn"] for r in late if r.get("gust_kn") is not None]
    g_early = [r["gust_kn"] for r in early if r.get("gust_kn") is not None]
    return {
        "wind_now": w_late, "wind_then": w_early, "d_wind": w_late - w_early,
        "gust_now": max(g_late) if g_late else None, "gust_then": max(g_early) if g_early else None,
        "d_gust": (max(g_late) - max(g_early)) if g_late and g_early else None,
        # direction only means something with some wind behind it
        "dir_now": _circ_mean([(r.get("dir"), 1) for r in late if (r.get("wind_kn") or 0) >= 3]),
        "dir_then": _circ_mean([(r.get("dir"), 1) for r in early if (r.get("wind_kn") or 0) >= 3]),
    }


def wind_trend(series: list, now_epoch: float, cfg: dict) -> Optional[dict]:
    """Blend the stations' trends by weight.

    series: [(label, weight, rows), ...]. Returns None when no station has
    an hour of history. kind is 'building', 'easing' or 'steady'."""
    parts = []
    for label, weight, rows in series:
        t = station_trend(rows or [], now_epoch)
        if t is not None and weight > 0:
            parts.append((label, weight, t))
    if not parts:
        return None
    tw = sum(w for _, w, _ in parts)
    d_wind = sum(w * t["d_wind"] for _, w, t in parts) / tw
    gp = [(w, t["d_gust"]) for _, w, t in parts if t["d_gust"] is not None]
    d_gust = sum(w * d for w, d in gp) / sum(w for w, _ in gp) if gp else None
    dir_now = _circ_mean([(t["dir_now"], w) for _, w, t in parts])
    dir_then = _circ_mean([(t["dir_then"], w) for _, w, t in parts])

    up = d_wind >= cfg["trend_wind_kn"] or (d_gust is not None and d_gust >= cfg["trend_gust_kn"])
    down = d_wind <= -cfg["trend_wind_kn"] or (d_gust is not None and d_gust <= -cfg["trend_gust_kn"])
    if up and down:                       # sustained and gusts disagree: go with the sustained wind
        up, down = d_wind > 0, d_wind < 0
    shift = _turn(dir_then, dir_now) if dir_now is not None and dir_then is not None else None
    return {"kind": "building" if up else "easing" if down else "steady",
            "d_wind": d_wind, "d_gust": d_gust, "dir_now": dir_now, "dir_then": dir_then,
            "shift": shift, "stations": [label for label, _, _ in parts]}


# ============================================================================
# 2. Pressure over the last 3 hours
# ============================================================================
def pressure_trend(rows: list, now_epoch: float, cfg: dict) -> Optional[dict]:
    """rows: [{"epoch", "pressure_mb"}, ...]. Compares the latest reading (no
    more than 30 min old) with the one nearest 3 hours earlier (2.5 to 3.5 h).
    None when there is no usable pair or the barometer reads nonsense."""
    good = sorted((r for r in rows if r.get("pressure_mb") is not None
                   and MB_PLAUSIBLE[0] <= r["pressure_mb"] <= MB_PLAUSIBLE[1]),
                  key=lambda r: r["epoch"])
    if not good:
        return None
    last = good[-1]
    if now_epoch - last["epoch"] > 30 * 60:
        return None
    target = last["epoch"] - 3 * 3600
    past = [r for r in good if abs(r["epoch"] - target) <= 30 * 60]
    if not past:
        return None
    then = min(past, key=lambda r: abs(r["epoch"] - target))
    hours = (last["epoch"] - then["epoch"]) / 3600
    change = (last["pressure_mb"] - then["pressure_mb"]) * 3 / hours     # per 3 hours
    if abs(change) < cfg["pressure_change_mb"]:
        kind = "steady"
    else:
        kind = ("falling" if change < 0 else "rising") + (" fast" if abs(change) >= cfg["pressure_fast_mb"] else "")
    return {"kind": kind, "change_mb": change, "now_mb": last["pressure_mb"]}


# ============================================================================
# 3. The next few hours against the HALT and resume lines
# ============================================================================
def adjust_forecast(hours: list, obs_wind, obs_gust, model_wind, model_gust, cfg: dict) -> tuple:
    """Shift the hourly forecast by what the stations read against the model
    right now. The shift is capped, and fades to nothing by the end of the
    window: the further out, the more the model is taken at its word.

    hours: [{"when": datetime, "wind", "gust", "dir"}, ...] soonest first.
    Returns (adjusted hours, wind shift, gust shift)."""
    cap = cfg["bias_max_kn"]
    bw = _clamp(obs_wind - model_wind, -cap, cap) if obs_wind is not None and model_wind is not None else 0.0
    bg = _clamp(obs_gust - model_gust, -cap, cap) if obs_gust is not None and model_gust is not None else 0.0
    n = max(len(hours), 1)
    out = []
    for i, h in enumerate(hours):
        fade = max(0.0, 1 - (i + 1) / (n + 1))
        out.append(dict(h,
                        wind=None if h.get("wind") is None else max(0.0, h["wind"] + bw * fade),
                        gust=None if h.get("gust") is None else max(0.0, h["gust"] + bg * fade)))
    return out, bw, bg


def _clock(t: datetime) -> str:
    return "noon" if (t.hour, t.minute) == (12, 0) else t.strftime("%-I %p") if t.minute == 0 else t.strftime("%-I:%M %p")


def activity_outlook(label: str, levels: list, hours: list, halted: bool,
                     wind_halt_now: bool, peak_text: Callable) -> str:
    """One line for one activity.

    levels: 'GO' / 'CAUTION' / 'STOP' for each forecast hour, from the wind
    rules ('CAUTION' = between the resume line and the HALT line).
    halted: the activity is at HALT now. wind_halt_now: wind is the reason."""
    end = _clock(hours[-1]["when"])
    if halted:
        if not wind_halt_now and all(lv != "STOP" for lv in levels):
            return (f"{label}: the HALT is not from wind, and wind is forecast to stay under the "
                    f"HALT line through {end}.")
        # first hour from which everything is under the resume line
        k = next((i for i in range(len(levels)) if all(lv == "GO" for lv in levels[i:])), None)
        if k is not None:
            return (f"{label}: forecast drops below the resume line around {_clock(hours[k]['when'])}. "
                    f"A CLEAR follows once the stations confirm it.")
        if all(lv != "STOP" for lv in levels[-2:]):
            return (f"{label}: forecast eases under the HALT line but not below the resume line; "
                    f"no CLEAR expected before {end}.")
        return f"{label}: likely to stay halted through {end}."
    k = next((i for i, lv in enumerate(levels) if lv == "STOP"), None)
    if k is not None:
        return f"{label}: likely to reach the HALT line around {_clock(hours[k]['when'])} ({peak_text(k)})."
    if any(lv == "CAUTION" for lv in levels):
        i = max(range(len(levels)), key=lambda j: (levels[j] == "CAUTION", hours[j].get("gust") or 0))
        return (f"{label}: forecast comes close to the HALT line around {_clock(hours[i]['when'])} "
                f"({peak_text(i)}) but stays under it through {end}.")
    return f"{label}: no HALT expected through {end}."


# ============================================================================
# Putting the lines together
# ============================================================================
def build_lines(*, now: datetime, cfg: dict, wind: Optional[dict], pressure: Optional[dict],
                pressure_station: Optional[str], forecast_lines: list, basis: Optional[str],
                is_offshore: Callable) -> list:
    """The outlook as plain lines, most useful first. Empty when nothing
    could be worked out."""
    lines = []
    if wind is not None:
        who = " and ".join(wind["stations"])
        dw, dg = wind["d_wind"], wind["d_gust"]
        if wind["kind"] == "steady":
            lines.append(f"Wind: steady over the last hour ({who}).")
        else:
            bits = []
            if abs(dw) >= 1:
                bits.append(f"{abs(round(dw))} kn sustained")
            if dg is not None and abs(dg) >= 1:
                bits.append(f"{abs(round(dg))} kn in the gusts")
            word = "up" if wind["kind"] == "building" else "down"
            detail = f" {word.capitalize()} " + " and ".join(bits) + " over the last hour" if bits else ""
            lines.append(f"Wind: {wind['kind']}.{detail} ({who}).")
        if wind["shift"] is not None and abs(wind["shift"]) >= cfg["shift_deg"]:
            a, b = compass(wind["dir_then"]), compass(wind["dir_now"])
            if a != b:
                line = f"Direction: swung from {a} to {b} in the last hour."
                if is_offshore(wind["dir_now"]) and not is_offshore(wind["dir_then"]):
                    line += " It is now offshore, which pushes paddle craft out."
                elif is_offshore(wind["dir_then"]) and not is_offshore(wind["dir_now"]):
                    line += " It is no longer offshore."
                lines.append(line)
    if pressure is not None:
        amt = abs(pressure["change_mb"])
        where = f" at {pressure_station}" if pressure_station else ""
        if pressure["kind"] == "steady":
            lines.append(f"Pressure: steady over the last 3 hours{where}.")
        else:
            line = (f"Pressure: {pressure['kind']}, {'down' if pressure['change_mb'] < 0 else 'up'} "
                    f"{amt:.1f} mb in 3 hours{where}.")
            if pressure["kind"] == "falling fast":
                line += " A fast fall usually means stronger wind is on the way."
            elif pressure["kind"] == "rising fast":
                line += " A fast rise often brings a gusty wind shift as the weather clears."
            lines.append(line)
    lines.extend(forecast_lines)
    if forecast_lines and basis:
        lines.append(basis)
    return lines


def forecast_part(*, hours: list, obs_wind, obs_gust, model_wind, model_gust, model_label: str,
                  activities: list, level_for: Callable, cfg: dict) -> tuple:
    """(lines per activity, basis line).

    activities: [{"label", "unit", "halted": bool, "wind_halt_now": bool}, ...]
    level_for(unit, wind, gust, direction) -> 'GO' / 'CAUTION' / 'STOP'."""
    if not hours:
        return [], None
    adj, bw, bg = adjust_forecast(hours, obs_wind, obs_gust, model_wind, model_gust, cfg)
    lines = []
    for a in activities:
        levels = [level_for(a["unit"], h.get("wind"), h.get("gust"), h.get("dir")) for h in adj]

        def peak_text(i, _adj=adj):
            h = _adj[i]
            g = f", gusts {round(h['gust'])}" if h.get("gust") is not None else ""
            return f"forecast {round(h['wind'])} kn{g} from the {compass(h.get('dir'))}"
        lines.append(activity_outlook(a["label"], levels, adj, a["halted"], a["wind_halt_now"], peak_text))
    if abs(bw) >= 1.5 or abs(bg) >= 1.5:
        def signed(v, what):
            return f"{'+' if v >= 0 else '−'}{abs(round(v))} kn {what}"
        parts = [signed(v, what) for v, what in ((bw, "sustained"), (bg, "in the gusts")) if abs(round(v)) >= 1]
        basis = (f"Based on the {model_label} hourly forecast, shifted {' and '.join(parts)} "
                 f"to match what the stations read now.")
    else:
        basis = f"Based on the {model_label} hourly forecast, which matches the stations right now."
    return lines, basis


def parse_hourly(payload: dict, now: datetime, hours: int, close_at: Optional[datetime] = None) -> list:
    """Open-Meteo hourly block -> the next `hours` whole hours after now, as
    [{"when", "wind", "gust", "dir"}, ...]. Stops at close_at if given."""
    h = (payload or {}).get("hourly") or {}

    def col(base):
        if isinstance(h.get(base), list):
            return h[base]
        for k, v in h.items():
            if k.startswith(base + "_") and isinstance(v, list):
                return v
        return []
    times, w, g, d = h.get("time") or [], col("wind_speed_10m"), col("wind_gusts_10m"), col("wind_direction_10m")
    out = []
    for i, stamp in enumerate(times):
        try:
            t = datetime.fromisoformat(stamp).replace(tzinfo=now.tzinfo)
        except (TypeError, ValueError):
            continue
        if t <= now or t > now + timedelta(hours=hours):
            continue
        if close_at is not None and t > close_at:
            continue
        wind = w[i] if i < len(w) else None
        if wind is None:
            continue
        out.append({"when": t, "wind": wind, "gust": g[i] if i < len(g) else None,
                    "dir": d[i] if i < len(d) else None})
    return out
