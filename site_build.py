"""
site_build.py: builds the West Harbor weather website's data file.

Runs as the last, optional step of the WFC Weather Monitor workflow:

    python site_build.py _site

It copies site/ into the output folder and writes data.json beside it:

  status    what this run of monitor.py read (status.json), cut down to the
            fields the page shows. Outside operating hours monitor.py writes
            no status.json, so the last published reading is carried over
            and marked as closed.
  forecast  the 72-hour consensus of the storm-briefing models (the same
            analysis briefing.py uses), plus temperature and rain chance.
  briefing  whether a storm briefing is on file, and the storm, if any, that
            the models agree on right now.

IT NEVER CHANGES A CALL. It reads status.json and state.json and writes only
into the output folder. The repository is public, so the page gets a fixed
list of fields: no station error text (it can hold request addresses with
keys), no email addresses, nothing from the environment.
"""

from __future__ import annotations

import json
import shutil
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
SITE_DIR = ROOT / "site"
STATUS_FILE = ROOT / "status.json"
STATE_FILE = ROOT / "state.json"
LIVE_DATA_URL = "https://jzaskors.github.io/WFC_Weather_Monitor/data.json"
OPEN_METEO = "https://api.open-meteo.com/v1/forecast"


def num(v, nd=1):
    return round(v, nd) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def text(v, limit=300):
    return v[:limit] if isinstance(v, str) else None


def staff_word(level) -> str:
    """Staff see two words only. Anything short of a HALT is CLEAR."""
    return "HALT" if level == "STOP" else "CLEAR"


def clean_status(s: dict) -> dict:
    """The fields the page shows, and nothing else."""
    mon = {a.get("id"): a for a in (s.get("monitor") or {}).get("activities") or []}
    limits = s.get("limits") or {}
    acts = []
    for a in s.get("activities") or []:
        aid = a.get("id")
        on_file = (mon.get(aid) or {}).get("on_file") or a.get("level")
        lim = limits.get(aid) or {}
        acts.append({
            "id": text(aid, 40), "label": text(a.get("label"), 60),
            # The call staff were last told, in their two words.
            "word": staff_word(on_file),
            "reasons": [text(r, 200) for r in (a.get("headline_reasons") or [])][:4]
            if on_file == "STOP" else [],
            "limits": {k: num(lim.get(k)) for k in
                       ("wind_halt", "gust_halt", "wind_resume", "gust_resume", "offshore_halt")},
        })
    ob = s.get("observation") or {}
    fc = s.get("forecast") or {}
    stations = []
    for st in s.get("stations") or []:
        ok = bool(st.get("ok"))
        stations.append({
            "label": text(st.get("label"), 60), "ok": ok, "weight": num(st.get("weight"), 2),
            "harbor": bool(st.get("harbor")),
            "wind_kn": num(st.get("wind_kn")) if ok else None,
            "gust_kn": num(st.get("gust_kn")) if ok else None,
            "dir_compass": text(st.get("dir_compass"), 4) if ok else None,
            "age_min": num(st.get("age_min"), 0) if ok else None,
        })
    lt = s.get("lightning") or None
    return {
        "generated_at": text(s.get("generated_at"), 40),
        "in_operating_hours": bool(s.get("in_operating_hours")),
        "activities": acts,
        "observation": {k: num(ob.get(k)) for k in ("wind_kn", "gust_kn", "dir_deg", "age_min")}
        | {"dir_compass": text(ob.get("dir_compass"), 4), "offshore": bool(ob.get("offshore")),
           "station": text(ob.get("station"), 60)},
        "forecast_now": {"source": text(fc.get("source"), 40), "wind_kn": num(fc.get("wind_kn")),
                         "gust_kn": num(fc.get("gust_kn")), "dir_compass": text(fc.get("dir_compass"), 4),
                         "agreement": text((fc.get("agreement") or {}).get("level"), 20)},
        "stations": stations,
        "lightning": {"distance_mi": num(lt.get("distance_mi")), "minutes_ago": num(lt.get("minutes_ago"), 0)}
        if isinstance(lt, dict) else None,
        "nws_alerts": [text(a if isinstance(a, str) else (a or {}).get("event"), 80)
                       for a in (s.get("nws_alerts") or [])][:6],
        "outlook": [text(x, 300) for x in (s.get("outlook") or [])][:8],
    }


def last_published() -> dict | None:
    import requests
    try:
        r = requests.get(LIVE_DATA_URL, timeout=15)
        return r.json() if r.status_code == 200 else None
    except Exception:
        return None


def status_part(now: datetime) -> dict | None:
    try:
        if STATUS_FILE.exists():
            s = json.loads(STATUS_FILE.read_text())
            gen = datetime.fromisoformat(s.get("generated_at"))
            if now - gen < timedelta(minutes=30):
                return clean_status(s) | {"closed": False}
    except Exception as e:
        print(f"site: status.json unreadable ({type(e).__name__})")
    prev = (last_published() or {}).get("status")
    if isinstance(prev, dict):
        return prev | {"closed": True}
    return None


def forecast_part(raw_site: dict, cfg: dict, now: datetime) -> tuple:
    """(forecast dict, briefing analysis) from the briefing models."""
    import briefing
    times, models, failed = briefing.fetch_models(raw_site, cfg, now)
    if len(models) < cfg["min_models"]:
        return None, None
    an = briefing.analyze(times, models, cfg)
    headline, bullets = briefing.build_bullets(an, cfg, now)
    r1 = lambda seq: [num(v) for v in seq]
    fc = {"times": [t.isoformat(timespec="minutes") for t in times],
          "wind": r1(an["wind"]), "gust": r1(an["gust"]), "lo": r1(an["lo"]), "hi": r1(an["hi"]),
          "dir": [num(v, 0) for v in an["dir"]], "wave": r1(an["wave"]),
          "models": [m for m in models], "models_failed": [n for n, _ in failed]}
    fc.update(extras(raw_site, times))
    brief = {"headline": text(headline), "bullets": [text(b) for b in bullets][:6],
             "events": [{"level_name": e.get("level_name"), "start": e["start"].isoformat(timespec="minutes"),
                         "end": e["end"].isoformat(timespec="minutes"), "peak_gust_kn": num(e.get("peak_gust_kn")),
                         "peak_kn": num(e.get("peak_kn")), "wave_ft": num(e.get("wave_ft"))}
                        for e in an["events"]]}
    return fc, brief


def extras(raw_site: dict, times: list) -> dict:
    """Temperature, rain chance and sky for the same hours (one best-match call)."""
    import requests
    try:
        r = requests.get(OPEN_METEO, timeout=20, params={
            "latitude": raw_site["location"]["lat"], "longitude": raw_site["location"]["lon"],
            "hourly": "temperature_2m,precipitation_probability,weather_code",
            "daily": "temperature_2m_max,temperature_2m_min,sunrise,sunset",
            "temperature_unit": "fahrenheit", "timezone": raw_site["timezone"], "forecast_days": 5})
        d = r.json()
        h = d.get("hourly") or {}
        idx = {t: i for i, t in enumerate(h.get("time") or [])}
        pick = lambda k, nd=0: [num((h.get(k) or [None] * len(idx))[idx[t.strftime("%Y-%m-%dT%H:%M")]], nd)
                                if t.strftime("%Y-%m-%dT%H:%M") in idx else None for t in times]
        dd = d.get("daily") or {}
        days = [{"date": text(t, 10), "tmax": num(a, 0), "tmin": num(b, 0),
                 "sunrise": text(c, 16), "sunset": text(e, 16)}
                for t, a, b, c, e in zip(dd.get("time") or [], dd.get("temperature_2m_max") or [],
                                         dd.get("temperature_2m_min") or [], dd.get("sunrise") or [],
                                         dd.get("sunset") or [])]
        return {"temp_f": pick("temperature_2m"), "rain_pct": pick("precipitation_probability"),
                "code": pick("weather_code"), "days": days}
    except Exception as e:
        print(f"site: temperature forecast unavailable ({type(e).__name__})")
        return {}


def briefing_on_file() -> dict | None:
    try:
        b = json.loads(STATE_FILE.read_text()).get("briefing") or {}
        sent = b.get("sent")
        last = text(b.get("slot"), 20)
        out = {"last_check_slot": last, "on_file": None}
        if isinstance(sent, dict):
            out["on_file"] = {"start": text(sent.get("start"), 40), "end": text(sent.get("end"), 40),
                              "gust": num(sent.get("gust"), 0), "level": num(sent.get("level"), 0),
                              "daybefore": bool(sent.get("daybefore")), "updates": num(sent.get("updates"), 0)}
        return out
    except Exception:
        return None


def main(argv: list) -> int:
    out = Path(argv[1] if len(argv) > 1 else "_site")
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(SITE_DIR, out)
    sys.path.insert(0, str(ROOT))
    import briefing
    raw_site, cfg = briefing.load_config()
    tz = ZoneInfo(raw_site["timezone"])
    now = datetime.now(tz)
    data = {"version": 1, "built_at": now.isoformat(timespec="seconds"),
            "site": {"name": raw_site.get("name"), "area": raw_site.get("area_name"),
                     "hours": raw_site.get("operating_hours"),
                     "offshore_arcs": [{"from": a.get("from"), "to": a.get("to")}
                                       for a in raw_site.get("offshore_arcs") or []],
                     "briefing": {"gust_kn": cfg.get("gust_kn"), "min_hours": cfg.get("min_hours"),
                                  "agree": cfg.get("gust_agree_count"), "check_hours": cfg.get("check_hours"),
                                  "wave_flag_ft": cfg.get("wave_flag_ft")}},
            "status": None, "forecast": None, "briefing": None}
    try:
        data["status"] = status_part(now)
    except Exception as e:
        print(f"site: status part failed ({type(e).__name__}: {e})")
    try:
        data["forecast"], live = forecast_part(raw_site, cfg, now)
    except Exception as e:
        live = None
        print(f"site: forecast part failed ({type(e).__name__}: {e})")
    data["briefing"] = (briefing_on_file() or {}) | {"live": live}
    (out / "data.json").write_text(json.dumps(data, separators=(",", ":")) + "\n")
    print(f"site: wrote {out / 'data.json'} ({(out / 'data.json').stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except Exception as e:
        print(f"site build failed (alerts unaffected): {type(e).__name__}: {e}")
        sys.exit(1)
