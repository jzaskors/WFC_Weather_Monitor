"""The website's "right now" figures. Display only: nothing here makes a call."""
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import monitor
import site_build
from wxcore.engine import Observation

TZ = ZoneInfo("America/New_York")
SRC = {s.id: s for s in monitor.SITE.observation_sources}


def readings():
    return [(SRC["wfc_tempest"], Observation(11.0, 17.0, 300, "WFC race dock (Tempest)", 2, air_temp_f=38.6)),
            (SRC["sagamore_wu"], Observation(9.0, 15.0, 290, "Sagamore YC (in harbor)", 4, air_temp_f=39.5))]


def test_overnight_the_page_gets_the_stations_as_they_read_now(monkeypatch):
    r = readings()
    monkeypatch.setattr(monitor, "fetch_observation", lambda: (
        monitor.blend_observations(r), [("Kings Point", "HTTP 500 https://x/?apiKey=SECRET", 0.08, "kp")], r))
    monkeypatch.setattr(monitor, "fetch_nws", lambda: {"names": ["Gale Warning"], "ok": True, "failed": []})
    now = datetime(2026, 12, 24, 5, 30, tzinfo=TZ)
    out = site_build.off_hours_readings(now)
    assert out["readings_live"] is True and out["generated_at"].startswith("2026-12-24T05:30")
    assert 9 < out["observation"]["wind_kn"] < 11 and out["observation"]["gust_kn"] == 17.0
    assert out["nws_alerts"] == ["Gale Warning"]
    assert out["lightning"] is None and out["outlook"] == []
    assert [s["ok"] for s in out["stations"]] == [True, True, False]
    assert "SECRET" not in json.dumps(out)          # why a station failed never reaches the page


def test_overnight_with_no_station_the_last_reading_stays(monkeypatch):
    monkeypatch.setattr(monitor, "fetch_observation", lambda: (None, [], []))
    assert site_build.off_hours_readings(datetime(2026, 12, 24, 5, 30, tzinfo=TZ)) == {}

    def boom():
        raise RuntimeError("down")
    monkeypatch.setattr(monitor, "fetch_observation", boom)
    assert site_build.off_hours_readings(datetime(2026, 12, 24, 5, 30, tzinfo=TZ)) == {}


def test_overnight_readings_replace_last_evenings_on_the_page(monkeypatch, tmp_path):
    evening = {"generated_at": "2026-12-23T19:58:00-05:00", "readings_live": True, "activities": [],
               "observation": {"wind_kn": 24.0}, "stations": [], "nws_alerts": ["Old Alert"], "outlook": ["Wind: x"]}
    monkeypatch.setattr(site_build, "STATUS_FILE", tmp_path / "none.json")
    monkeypatch.setattr(site_build, "last_published", lambda: {"status": dict(evening)})
    r = readings()
    monkeypatch.setattr(monitor, "fetch_observation", lambda: (monitor.blend_observations(r), [], r))
    monkeypatch.setattr(monitor, "fetch_nws", lambda: {"names": [], "ok": False, "failed": ["point"]})
    now = datetime(2026, 12, 24, 5, 30, tzinfo=TZ)
    st = site_build.status_part(now)
    assert st["closed"] is True and st["readings_live"] is True
    assert st["observation"]["wind_kn"] < 12
    assert st["nws_alerts"] == ["Old Alert"]         # alerts could not be read: keep what was known
    # and when the stations do not answer, the flag from the earlier build is not carried over
    monkeypatch.setattr(monitor, "fetch_observation", lambda: (None, [], []))
    st = site_build.status_part(now)
    assert st["closed"] is True and "readings_live" not in st and st["observation"]["wind_kn"] == 24.0


def test_air_and_waves_now_come_from_the_readings():
    st = {"stations": site_build.clean_stations(monitor.station_rows(readings(), [])),
          "observation": {"wind_kn": 20.0, "dir_deg": 0.0}}
    cfg = {"fetch_nm": {"N": 1.6, "NNE": 1.2}}
    site_build.now_extras(st, cfg)
    assert st["air_now"] == {"temp_f": 38.6, "station": "WFC race dock (Tempest)"}   # heaviest station wins
    assert st["wave_now_ft"] > 0
    st = {"stations": [], "observation": {"wind_kn": 20.0, "dir_deg": None}}
    site_build.now_extras(st, cfg)
    assert st["air_now"] is None and st["wave_now_ft"] is None


def test_measured_reasons_are_listed_first():
    s = {"activities": [{"id": "paddle", "label": "Kayak / SUP rentals", "level": "STOP", "headline_reasons": [
        "Heavy rain (1.32 in/hr)", "Forecast: gusts 39 kn by noon",
        "Gusts 36 kn — MEASURED at 2 stations, weighted"]}]}
    assert site_build.clean_status(s)["activities"][0]["reasons"][0].startswith("Gusts 36 kn")
