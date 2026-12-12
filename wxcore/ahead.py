"""
The forecast for the next hour, in the shape the engine judges.

Pure functions only: no network and no clock reads. monitor.py fetches the
primary model's hourly forecast and hands it here; what comes back is the
short list of moments (AheadPoints) that engine.ahead_findings holds against
each activity's limits.

Three steps:
  1. parse_hourly   Open-Meteo's hourly block -> the next whole hours.
  2. shift_hours    move the forecast by what the stations read against the
                    model right now (capped, fading with distance), so a
                    model that runs high or low at the dock is corrected.
  3. window_points  the moments inside the close-ahead window: every whole
                    hour in it, plus the forecast at the window's far edge.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

from .engine import AheadPoint


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def clock(t: datetime) -> str:
    if (t.hour, t.minute) == (12, 0):
        return "noon"
    return t.strftime("%-I %p") if t.minute == 0 else t.strftime("%-I:%M %p")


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


def shift_hours(hours: list, obs_wind, obs_gust, model_wind, model_gust, cap: float) -> tuple:
    """Shift the hourly forecast by what the stations read against the model
    right now. The shift is capped at `cap` knots, and fades to nothing by the
    end of the list: the further out, the more the model is taken at its word.

    hours: [{"when": datetime, "wind", "gust", "dir"}, ...] soonest first.
    Returns (shifted hours, wind shift, gust shift)."""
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


def _between(a, b, frac):
    if a is None or b is None:
        return b if frac >= 0.5 else a
    return a + (b - a) * frac


def window_points(hours: list, now: datetime, minutes: float,
                  close_at: Optional[datetime] = None) -> Optional[list]:
    """The forecast moments inside (now, now + minutes].

    hours: shifted hourly forecast, soonest first (see shift_hours).
    close_at: closing time today; nothing after it is looked at, because
    closing an activity for wind that arrives after hours helps nobody.

    Returns AheadPoints, soonest first: each whole hour inside the window,
    then the forecast at the window's far edge (read off the line between
    the two hours either side of it). Returns None when the forecast does
    not cover the window, so the caller falls back to the rule as it was.
    An empty list means the window is covered and there is nothing in it
    (only possible in the last minutes before closing)."""
    end = now + timedelta(minutes=minutes)
    if close_at is not None and end > close_at:
        end = close_at
    if end <= now:
        return []
    hrs = sorted((h for h in hours or () if h.get("when") is not None and h["when"] > now),
                 key=lambda h: h["when"])
    if not hrs or hrs[0]["when"] - now > timedelta(minutes=61):
        return None                       # the next hour is missing: no forecast to judge
    pts = [AheadPoint(clock(h["when"]), h.get("wind"), h.get("gust"), h.get("dir"))
           for h in hrs if h["when"] <= end]
    if not any(h["when"] == end for h in hrs):
        before = [h for h in hrs if h["when"] < end]
        after = [h for h in hrs if h["when"] > end]
        if before and after:
            a, b = before[-1], after[0]
            span = (b["when"] - a["when"]).total_seconds()
            if span > 3600 + 60:
                return None               # a gap in the hourly forecast right where we need it
            frac = (end - a["when"]).total_seconds() / span
            pts.append(AheadPoint(clock(end), _between(a.get("wind"), b.get("wind"), frac),
                                  _between(a.get("gust"), b.get("gust"), frac),
                                  b.get("dir") if frac >= 0.5 else a.get("dir")))
        elif before and not after:
            return None                   # forecast ends inside the window
        elif after and (close_at is None or after[0]["when"] <= close_at):
            # A window shorter than the gap to the next whole hour: judge that
            # hour (its gust figure covers the hour leading up to it).
            h = after[0]
            pts.append(AheadPoint(clock(h["when"]), h.get("wind"), h.get("gust"), h.get("dir")))
    return pts


def ahead_from_hourly(hours: list, now: datetime, minutes: float, *, obs_wind=None, obs_gust=None,
                      model_wind=None, model_gust=None, cap: float = 8,
                      close_at: Optional[datetime] = None) -> tuple:
    """(AheadPoints or None, wind shift, gust shift) from the raw hourly forecast."""
    shifted, bw, bg = shift_hours(hours or [], obs_wind, obs_gust, model_wind, model_gust, cap)
    return window_points(shifted, now, minutes, close_at), bw, bg
