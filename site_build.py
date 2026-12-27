"""
site_build.py: builds the West Harbor weather website's data file.

Runs as the last, optional step of the WFC Weather Monitor workflow:

    python site_build.py _site

It copies site/ into the output folder and writes data.json beside it:

  status    what this run of monitor.py read (status.json), cut down to the
            fields the page shows. Outside operating hours monitor.py writes
            no status.json: the stations are read here instead, for display
            only, and the activities are marked as closed. If no station
            answers, the last published reading is carried over.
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


def clean_observation(ob: dict) -> dict:
    return ({k: num(ob.get(k)) for k in ("wind_kn", "gust_kn", "dir_deg", "age_min")}
            | {"dir_compass": text(ob.get("dir_compass"), 4), "offshore": bool(ob.get("offshore")),
               "station": text(ob.get("station"), 60)})


def clean_stations(rows) -> list:
    """Each station's numbers and nothing else: the reason a station did not
    answer can hold a request address, so it never reaches the page."""
    out = []
    for st in rows or []:
        ok = bool(st.get("ok"))
        out.append({
            "label": text(st.get("label"), 60), "ok": ok, "weight": num(st.get("weight"), 2),
            "harbor": bool(st.get("harbor")),
            "wind_kn": num(st.get("wind_kn")) if ok else None,
            "gust_kn": num(st.get("gust_kn")) if ok else None,
            "dir_compass": text(st.get("dir_compass"), 4) if ok else None,
            "age_min": num(st.get("age_min"), 0) if ok else None,
            "air_temp_f": num(st.get("air_temp_f")) if ok else None,
        })
    return out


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
            # What was measured comes before what is forecast.
            "reasons": [text(r, 200) for r in sorted(a.get("headline_reasons") or [],
                                                     key=lambda r: "MEASURED" not in str(r))][:4]
            if on_file == "STOP" else [],
            "limits": {k: num(lim.get(k)) for k in
                       ("wind_halt", "gust_halt", "wind_resume", "gust_resume", "offshore_halt")},
        })
    ob = s.get("observation") or {}
    fc = s.get("forecast") or {}
    lt = s.get("lightning") or None
    return {
        "generated_at": text(s.get("generated_at"), 40),
        "in_operating_hours": bool(s.get("in_operating_hours")),
        "activities": acts,
        "observation": clean_observation(ob),
        "forecast_now": {"source": text(fc.get("source"), 40), "wind_kn": num(fc.get("wind_kn")),
                         "gust_kn": num(fc.get("gust_kn")), "dir_compass": text(fc.get("dir_compass"), 4),
                         "agreement": text((fc.get("agreement") or {}).get("level"), 20)},
        "stations": clean_stations(s.get("stations")),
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
        prev.pop("readings_live", None)
        return prev | {"closed": True} | off_hours_readings(now)
    return None


def off_hours_readings(now: datetime) -> dict:
    """The stations as they read right now, for the hours the monitor does not
    check (overnight), so the page's wind is never last evening's.

    Display only. It reads the stations and nothing else: no call is made, no
    alert is sent and state.json is not touched. Returns {} when no station
    answers, and the page then keeps the last reading, marked as such."""
    try:
        import monitor
        obs, skipped, readings = monitor.fetch_observation()
        if obs is None:
            return {}
        ob = {"wind_kn": obs.wind_kn, "gust_kn": obs.gust_kn, "dir_deg": obs.dir_deg,
              "age_min": obs.age_min, "dir_compass": monitor.compass(obs.dir_deg),
              "station": obs.station,
              "offshore": obs.dir_deg is not None and any(
                  (obs.dir_deg - a["from"]) % 360 <= (a["to"] - a["from"]) % 360
                  for a in offshore_arcs())}
        nws = monitor.fetch_nws()
        out = {"generated_at": now.isoformat(timespec="seconds"), "readings_live": True,
               "observation": clean_observation(ob),
               "stations": clean_stations(monitor.station_rows(readings, skipped)),
               # Not read overnight, so last evening's are not carried over.
               "lightning": None, "outlook": []}
        if nws.get("ok"):
            out["nws_alerts"] = [text(a, 80) for a in nws.get("names") or []][:6]
        return out
    except Exception as e:
        print(f"site: off-hours readings unavailable ({type(e).__name__})")
        return {}


def offshore_arcs() -> list:
    try:
        raw = json.loads((ROOT / "sites" / "wfc.json").read_text())
        return [{"from": float(a["from"]), "to": float(a["to"])} for a in raw.get("offshore_arcs") or []]
    except Exception:
        return []


def now_extras(status: dict, cfg: dict) -> None:
    """Two "right now" figures from the readings rather than the forecast:
    air temperature at the best station that reports one, and the harbor wave
    estimate worked from the measured wind. Display only."""
    import briefing
    best = max((st for st in status.get("stations") or [] if st.get("ok") and st.get("air_temp_f") is not None),
               key=lambda st: st.get("weight") or 0, default=None)
    status["air_now"] = {"temp_f": best["air_temp_f"], "station": best["label"]} if best else None
    ob = status.get("observation") or {}
    status["wave_now_ft"] = None
    if ob.get("wind_kn") is not None and ob.get("dir_deg") is not None:
        status["wave_now_ft"] = num(briefing.wave_ft(ob["wind_kn"], briefing.fetch_for(ob["dir_deg"], cfg["fetch_nm"])))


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
            "hourly": "temperature_2m,precipitation_probability,weather_code,precipitation,snowfall",
            "daily": "temperature_2m_max,temperature_2m_min,sunrise,sunset",
            "temperature_unit": "fahrenheit", "precipitation_unit": "inch", "timezone": raw_site["timezone"], "forecast_days": 5})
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
                "code": pick("weather_code"), "precip_in": pick("precipitation", 2),
                "snow_in": pick("snowfall", 1), "days": days}
    except Exception as e:
        print(f"site: temperature forecast unavailable ({type(e).__name__})")
        return {}


PROGRAMS_FILE = ROOT / "sites" / "programs.json"
DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def program_sessions(sch: dict, now: datetime, days: int = 8) -> list:
    """The next sessions of a weekly program, today included until it ends."""
    if not isinstance(sch, dict):
        return []
    wk = {DAYS.index(d[:3].title()) for d in sch.get("weekdays") or [] if d[:3].title() in DAYS}
    season = sch.get("season") or {}
    lo, hi = season.get("from") or "0000", season.get("to") or "9999"
    extra, skip = set(sch.get("extra_dates") or []), set(sch.get("skip_dates") or [])
    sh, sm = (int(x) for x in sch["start"].split(":"))
    eh, em = (int(x) for x in sch["end"].split(":"))
    out = []
    for k in range(days):
        d = (now + timedelta(days=k)).date()
        key = d.isoformat()
        if key in skip or not (key in extra or (d.weekday() in wk and lo <= key <= hi)):
            continue
        start = now.replace(year=d.year, month=d.month, day=d.day, hour=sh, minute=sm, second=0, microsecond=0)
        end = start.replace(hour=eh, minute=em)
        if end > now:
            out.append({"date": key, "start": start.isoformat(timespec="minutes"),
                        "end": end.isoformat(timespec="minutes")})
    return out


def programs_part(now: datetime) -> list:
    try:
        progs = json.loads(PROGRAMS_FILE.read_text()).get("programs") or []
    except Exception as e:
        print(f"site: programs.json unreadable ({type(e).__name__})")
        return []
    out = []
    for p in progs:
        sch = p.get("schedule")
        try:
            sessions = program_sessions(sch, now)
        except Exception as e:
            print(f"site: program {p.get('id')} schedule unreadable ({type(e).__name__}: {e})")
            sessions = []
        out.append({"id": text(p.get("id"), 40), "name": text(p.get("name"), 60),
                    "blurb": text(p.get("blurb"), 120), "activity": text(p.get("activity"), 40),
                    "start": text((sch or {}).get("start"), 5), "end": text((sch or {}).get("end"), 5),
                    "weekdays": [text(d, 3) for d in (sch or {}).get("weekdays") or []][:7],
                    "sessions": sessions[:4]})
    return out


def water_part() -> dict | None:
    """Water temperature: the WLIS buoy's latest reading, else the marine model."""
    import requests
    try:
        txt = requests.get("https://www.ndbc.noaa.gov/data/realtime2/44040.txt", timeout=15).text
        for line in txt.splitlines()[:30]:
            p = line.split()
            if line.startswith("#") or len(p) < 15 or p[14] == "MM":
                continue
            t = datetime(int(p[0]), int(p[1]), int(p[2]), int(p[3]), int(p[4]), tzinfo=ZoneInfo("UTC"))
            return {"temp_f": num(float(p[14]) * 9 / 5 + 32), "source": "WLIS buoy",
                    "at": t.isoformat(timespec="minutes")}
    except Exception as e:
        print(f"site: buoy water temp unavailable ({type(e).__name__})")
    try:
        m = requests.get("https://marine-api.open-meteo.com/v1/marine", timeout=15, params={
            "latitude": 40.876, "longitude": -73.530, "current": "sea_surface_temperature"}).json()
        sst = (m.get("current") or {}).get("sea_surface_temperature")
        if isinstance(sst, (int, float)):
            return {"temp_f": num(sst * 9 / 5 + 32), "source": "marine model", "at": None}
    except Exception as e:
        print(f"site: model water temp unavailable ({type(e).__name__})")
    return None


NOAA_TIDES = "https://api.tidesandcurrents.noaa.gov/api/prod/datagetter"


def parse_tides(payload: dict, tz) -> list:
    """NOAA's predicted highs and lows as [{"t": ISO time, "ft": height, "type": "H" or "L"}, ...],
    in time order. Heights are feet above MLLW; NOAA gives times in local time."""
    out = []
    for p in (payload or {}).get("predictions") or []:
        try:
            t = datetime.strptime(p["t"], "%Y-%m-%d %H:%M").replace(tzinfo=tz)
            kind = str(p.get("type") or "").upper()[:1]
            if kind in ("H", "L"):
                out.append({"t": t.isoformat(timespec="minutes"), "ft": round(float(p["v"]), 1), "type": kind})
        except (KeyError, TypeError, ValueError):
            continue
    return sorted(out, key=lambda e: e["t"])


def tides_part(raw_site: dict, now: datetime) -> dict | None:
    """Predicted tides for the page: yesterday through three days ahead, so the
    curve can be drawn through "now". Display only; no call reads it."""
    import requests
    cfg = raw_site.get("tides") or {}
    station = str(cfg.get("station") or "").strip()
    if not station:
        return None
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    events = []
    try:
        r = requests.get(NOAA_TIDES, timeout=15, params={
            "product": "predictions", "application": "harbor_weather_page", "station": station,
            "begin_date": (day - timedelta(days=1)).strftime("%Y%m%d"),
            "end_date": (day + timedelta(days=3)).strftime("%Y%m%d"),
            "datum": "MLLW", "time_zone": "lst_ldt", "units": "english", "interval": "hilo", "format": "json"})
        events = parse_tides(r.json(), now.tzinfo)
        if not events:
            print(f"site: NOAA gave no tide predictions for station {station} (HTTP {r.status_code})")
    except Exception as e:
        print(f"site: tide predictions unavailable ({type(e).__name__})")
    if not events:
        # Predictions do not change, so the last published set is as good while it still covers tomorrow.
        prev = (last_published() or {}).get("tides") or {}
        ev = prev.get("events") or []
        if prev.get("station") == station and ev and str(ev[-1].get("t")) > (now + timedelta(hours=30)).isoformat():
            events = ev
            print("site: tide predictions carried over from the last published page")
    if not events:
        return None
    print(f"site: tides: {len(events)} highs and lows for NOAA station {station}, to {events[-1]['t']}")
    return {"station": station, "label": text(cfg.get("label"), 60) or "NOAA station " + station, "datum": "MLLW",
            "days": [(day + timedelta(days=k)).isoformat(timespec="minutes") for k in range(4)],
            "events": events}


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


def log_programs(data: dict) -> None:
    """One line per upcoming session, so a run log shows what the page shows."""
    f = data.get("forecast") or {}
    times = f.get("times") or []
    for p in data.get("programs") or []:
        for ses in p.get("sessions") or []:
            st, en = datetime.fromisoformat(ses["start"]), datetime.fromisoformat(ses["end"])
            rows = [i for i, t in enumerate(times)
                    if st.replace(minute=0) <= datetime.fromisoformat(t) <= en]
            if not rows:
                print(f"site: {p['id']} {ses['date']}: beyond the forecast")
                continue
            pick = lambda k: [(f.get(k) or [None] * len(times))[i] for i in rows]
            print(f"site: {p['id']} {ses['date']}: wind {pick('wind')} gust {pick('gust')} "
                  f"dir {pick('dir')} wave {pick('wave')} temp {pick('temp_f')} rain% {pick('rain_pct')} "
                  f"precip {pick('precip_in')} snow {pick('snow_in')} water {(data.get('water') or {}).get('temp_f')}")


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
            "status": None, "forecast": None, "briefing": None, "programs": [], "water": None, "tides": None}
    try:
        data["status"] = status_part(now)
    except Exception as e:
        print(f"site: status part failed ({type(e).__name__}: {e})")
    try:
        if data["status"]:
            now_extras(data["status"], cfg)
    except Exception as e:
        print(f"site: now figures failed ({type(e).__name__})")
    try:
        data["forecast"], live = forecast_part(raw_site, cfg, now)
    except Exception as e:
        live = None
        print(f"site: forecast part failed ({type(e).__name__}: {e})")
    data["briefing"] = (briefing_on_file() or {}) | {"live": live}
    try:
        data["programs"] = programs_part(now)
        data["water"] = water_part()
        log_programs(data)
    except Exception as e:
        print(f"site: programs part failed ({type(e).__name__}: {e})")
    try:
        data["tides"] = tides_part(raw_site, now)
    except Exception as e:
        print(f"site: tides part failed ({type(e).__name__})")
    (out / "data.json").write_text(json.dumps(data, separators=(",", ":")) + "\n")
    print(f"site: wrote {out / 'data.json'} ({(out / 'data.json').stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except Exception as e:
        print(f"site build failed (alerts unaffected): {type(e).__name__}: {e}")
        sys.exit(1)
