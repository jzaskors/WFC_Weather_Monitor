"""Tide predictions on the website. Display only: the monitor never reads them."""
from datetime import datetime
from zoneinfo import ZoneInfo

import requests

import site_build

TZ = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 27, 11, 50, tzinfo=TZ)
NOAA = {"predictions": [
    {"t": "2026-12-27 13:40", "v": "8.012", "type": "H"},
    {"t": "2026-12-27 01:21", "v": "7.498", "type": "H"},
    {"t": "2026-12-27 07:38", "v": "-0.412", "type": "L"},
    {"t": "2026-12-27 20:16", "v": "-0.688", "type": "L"},
    {"t": "bad", "v": "1", "type": "H"},
]}


class Reply:
    status_code = 200

    def __init__(self, body):
        self.body = body

    def json(self):
        return self.body


def test_noaa_highs_and_lows_are_parsed_in_time_order():
    ev = site_build.parse_tides(NOAA, TZ)
    assert [e["type"] for e in ev] == ["H", "L", "H", "L"]
    assert ev[0] == {"t": "2026-12-27T01:21-05:00", "ft": 7.5, "type": "H"}
    assert ev[1]["ft"] == -0.4
    assert site_build.parse_tides({"error": {"message": "No data"}}, TZ) == []


def test_tides_part_asks_for_yesterday_to_three_days_ahead(monkeypatch):
    seen = {}

    def get(url, **kw):
        seen.update(kw["params"])
        return Reply(NOAA)

    monkeypatch.setattr(requests, "get", get)
    t = site_build.tides_part({"tides": {"station": "8516201", "label": "Oyster Bay Harbor"}}, NOW)
    assert seen["station"] == "8516201" and seen["interval"] == "hilo" and seen["datum"] == "MLLW"
    assert (seen["begin_date"], seen["end_date"]) == ("20261226", "20261230")
    assert t["label"] == "Oyster Bay Harbor" and len(t["events"]) == 4
    assert t["days"][0] == "2026-12-27T00:00-05:00" and len(t["days"]) == 4


def test_no_station_or_no_answer_means_no_tide_section(monkeypatch):
    assert site_build.tides_part({}, NOW) is None

    def boom(url, **kw):
        raise requests.ConnectionError("down")

    monkeypatch.setattr(requests, "get", boom)
    monkeypatch.setattr(site_build, "last_published", lambda: None)
    assert site_build.tides_part({"tides": {"station": "8516201"}}, NOW) is None


def test_when_noaa_is_down_the_last_published_tides_are_kept_while_they_cover_tomorrow(monkeypatch):
    monkeypatch.setattr(requests, "get", lambda url, **kw: Reply({"error": {"message": "down"}}))
    good = {"station": "8516201", "events": [{"t": "2026-12-29T02:10-05:00", "ft": 7.2, "type": "H"}]}
    monkeypatch.setattr(site_build, "last_published", lambda: {"tides": good})
    assert site_build.tides_part({"tides": {"station": "8516201"}}, NOW)["events"] == good["events"]
    old = {"station": "8516201", "events": [{"t": "2026-12-27T20:16-05:00", "ft": -0.7, "type": "L"}]}
    monkeypatch.setattr(site_build, "last_published", lambda: {"tides": old})
    assert site_build.tides_part({"tides": {"station": "8516201"}}, NOW) is None
