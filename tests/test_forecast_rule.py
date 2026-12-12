"""
Tests for the forecast rule (Jonathan, Dec 12 2026):

  1. Measured wind decides. With a station reporting, the model's wind for
     right now no longer closes anything by itself.
  2. If the hourly forecast, shifted to match the stations, reaches an
     activity's HALT line within the next 60 minutes, that activity closes.
  3. Reopening is unchanged: three checks in a row under the resume line,
     and the hour ahead has to be under it too.
  4. Lightning and the sudden-storm NWS warnings still close at once.

Run:  python -m pytest tests -q
"""

import copy
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from wxcore import Conditions, Observation, advance, assess, classify_nws, site_from_dict   # noqa: E402
from wxcore.ahead import ahead_from_hourly, parse_hourly, shift_hours, window_points        # noqa: E402
from wxcore.engine import AheadPoint, Lightning, activity_call, ahead_findings              # noqa: E402
import outlook                                                                               # noqa: E402

RAW = json.loads((ROOT / "sites" / "wfc.json").read_text())
TZ = ZoneInfo("America/New_York")


def site(enabled=True, minutes=60):
    d = copy.deepcopy(RAW)
    d["forecast_rule"] = {"enabled": enabled, "close_ahead_min": minutes}
    return site_from_dict(d)


ON, OFF = site(True), site(False)
PADDLE, SAIL = ON.activity("paddle"), ON.activity("sail")      # kayaks 14/18 (offshore 12), sailing 22/25


def obs(wind, gust, direction=300):
    return Observation(wind_kn=wind, gust_kn=gust, dir_deg=direction, station="WFC race dock", age_min=2)


def at(h, m=0):
    return datetime(2026, 12, 12, h, m, tzinfo=TZ)


def hours(start_hour, rows):
    """rows: [(wind, gust, dir), ...] for start_hour, start_hour+1, ..."""
    return [{"when": at(start_hour) + timedelta(hours=i), "wind": w, "gust": g, "dir": d}
            for i, (w, g, d) in enumerate(rows)]


def level(unit, cond, o, s=ON, ahead=None, **kw):
    return activity_call(unit, cond, o, s, ahead=ahead, **kw)["call"].level


# --------------------------------------------------------------------------
# 1. Measured wind decides
# --------------------------------------------------------------------------
def test_model_now_over_the_line_does_not_close_when_a_station_reads_calm():
    cond = Conditions(wind_kn=20, gust_kn=30, dir_deg=300)          # model says it is howling now
    calm_ahead = [AheadPoint("3 PM", 6, 9, 300)]
    assert level(PADDLE, cond, obs(5, 8), ahead=calm_ahead) == "GO"
    assert level(SAIL, cond, obs(5, 8), ahead=calm_ahead) == "GO"


def test_rule_off_keeps_the_old_behaviour_exactly():
    cond = Conditions(wind_kn=20, gust_kn=30, dir_deg=300)
    calm_ahead = [AheadPoint("3 PM", 6, 9, 300)]
    assert level(PADDLE, cond, obs(5, 8), s=OFF, ahead=calm_ahead) == "STOP"
    assert level(PADDLE, cond, obs(5, 8), s=OFF, ahead=None) == "STOP"


def test_no_hourly_forecast_falls_back_to_the_old_behaviour():
    cond = Conditions(wind_kn=20, gust_kn=30, dir_deg=300)
    assert level(PADDLE, cond, obs(5, 8), ahead=None) == "STOP"


def test_no_station_reporting_still_judges_the_model_now():
    cond = Conditions(wind_kn=20, gust_kn=30, dir_deg=300)
    assert level(PADDLE, cond, None, ahead=[AheadPoint("3 PM", 6, 9, 300)]) == "STOP"


def test_measured_wind_over_the_line_closes_whatever_the_forecast_says():
    cond = Conditions(wind_kn=4, gust_kn=6, dir_deg=300)
    r = activity_call(PADDLE, cond, obs(15, 19), ON, ahead=[AheadPoint("3 PM", 4, 6, 300)])
    assert r["call"].level == "STOP" and r["observed_level"] == "STOP"
    assert level(SAIL, cond, obs(15, 19), ahead=[AheadPoint("3 PM", 4, 6, 300)]) == "GO"


# --------------------------------------------------------------------------
# 2. Closing one hour ahead
# --------------------------------------------------------------------------
def test_forecast_reaching_the_line_within_the_hour_closes_that_activity_only():
    cond = Conditions(wind_kn=8, gust_kn=11, dir_deg=300)
    ahead = [AheadPoint("3 PM", 13, 19, 300)]                        # kayak gust line is 18, sailing 25
    r = activity_call(PADDLE, cond, obs(8, 11), ON, ahead=ahead)
    assert r["call"].level == "STOP"
    assert r["observed_level"] == "GO" and r["forecast_level"] == "STOP"
    f = [x for x in r["call"].findings if x.level == "STOP"]
    assert [x.code for x in f] == ["forecast_gust"]
    assert f[0].text == "Forecast: gusts 19 kn by 3 PM"
    assert level(SAIL, cond, obs(8, 11), ahead=ahead) == "GO"


def test_forecast_under_the_lines_closes_nothing():
    cond = Conditions(wind_kn=8, gust_kn=11, dir_deg=300)
    assert level(PADDLE, cond, obs(8, 11), ahead=[AheadPoint("3 PM", 9, 13, 300)]) == "GO"


def test_forecast_offshore_wind_closes_kayaks():
    cond = Conditions(wind_kn=5, gust_kn=8, dir_deg=300)
    ahead = [AheadPoint("3 PM", 12.4, 15, 200)]                      # 200 deg is offshore (150-240)
    r = activity_call(PADDLE, cond, obs(5, 8), ON, ahead=ahead)
    assert r["call"].level == "STOP"
    assert any(f.code == "forecast_offshore_wind" and f.level == "STOP" for f in r["call"].findings)
    assert level(SAIL, cond, obs(5, 8), ahead=ahead) == "GO"


def test_the_first_moment_over_the_line_is_the_one_reported():
    pts = [AheadPoint("3 PM", 10, 19, 300), AheadPoint("3:10 PM", 10, 24, 300)]
    c = ahead_findings(PADDLE.limits, pts, ON)
    assert [f.text for f in c.findings if f.code == "forecast_gust"] == ["Forecast: gusts 19 kn by 3 PM"]


def test_window_takes_each_whole_hour_and_the_far_edge():
    hrs = hours(15, [(10, 14, 300), (20, 28, 300), (22, 30, 300)])   # 3 PM, 4 PM, 5 PM
    pts = window_points(hrs, at(14, 10), 60)
    assert [p.label for p in pts] == ["3 PM", "3:10 PM"]
    assert abs(pts[1].gust_kn - (14 + (28 - 14) * 10 / 60)) < 1e-6   # read off the line from 3 PM to 4 PM
    assert [p.label for p in window_points(hrs, at(14, 0), 60)] == ["3 PM"]


def test_wind_two_hours_out_does_not_close_now():
    hrs = hours(15, [(8, 11, 300), (9, 12, 300), (20, 30, 300)])     # the blow arrives at 5 PM
    pts, _, _ = ahead_from_hourly(hrs, at(14, 30), 60)
    assert ahead_findings(PADDLE.limits, pts, ON).level == "GO"
    pts, _, _ = ahead_from_hourly(hrs, at(16, 0), 60)                # at 4 PM it is an hour away
    assert ahead_findings(PADDLE.limits, pts, ON).level == "STOP"


def test_nothing_past_closing_time_is_judged():
    hrs = hours(20, [(8, 11, 300), (25, 35, 300)])                   # 8 PM calm, 9 PM blowing
    close = at(20)
    pts = window_points(hrs, at(19, 30), 60, close)
    assert [p.label for p in pts] == ["8 PM"]
    assert ahead_findings(PADDLE.limits, pts, ON).level == "GO"


def test_missing_next_hour_means_no_forecast_not_a_calm_one():
    assert window_points([], at(14, 10), 60) is None
    assert window_points(hours(17, [(5, 8, 300)]), at(14, 10), 60) is None   # first hour on file is 5 PM
    assert window_points(hours(15, [(5, 8, 300)]), at(14, 10), 60) is None   # ends inside the window


def test_forecast_is_shifted_to_the_stations_before_it_is_judged():
    hrs = hours(15, [(16, 24, 300)] + [(16, 24, 300)] * 5)
    # Model has 24 kn gusts now and the dock reads 12: the model is running 12 high, capped at 8.
    pts, bw, bg = ahead_from_hourly(hrs, at(14, 0), 60, obs_wind=6, obs_gust=12,
                                    model_wind=16, model_gust=24, cap=8)
    assert (bw, bg) == (-8, -8)
    assert pts[0].gust_kn < 18 and ahead_findings(PADDLE.limits, pts, ON).level != "STOP"
    # Unshifted, the same forecast would have closed kayaks.
    raw, _, _ = ahead_from_hourly(hrs, at(14, 0), 60)
    assert ahead_findings(PADDLE.limits, raw, ON).level == "STOP"


def test_shift_is_the_same_sum_the_outlook_uses():
    hrs = hours(15, [(10, 15, 300), (12, 18, 300), (14, 20, 300)])
    a = shift_hours(hrs, 12, 20, 9, 13, 8)
    b = outlook.adjust_forecast(hrs, 12, 20, 9, 13, {"bias_max_kn": 8})
    assert a == b


def test_parse_hourly_reads_open_meteo_and_model_suffixed_columns():
    payload = {"hourly": {"time": ["2026-12-12T14:00", "2026-12-12T15:00", "2026-12-12T16:00"],
                          "wind_speed_10m_ncep_hrrr_conus": [5, 9, 12],
                          "wind_gusts_10m_ncep_hrrr_conus": [8, 14, 19],
                          "wind_direction_10m_ncep_hrrr_conus": [300, 310, 320]}}
    out = parse_hourly(payload, at(14, 10), 6)
    assert [(h["when"].hour, h["wind"], h["gust"], h["dir"]) for h in out] == [(15, 9, 14, 310), (16, 12, 19, 320)]


# --------------------------------------------------------------------------
# 3. Reopening
# --------------------------------------------------------------------------
def test_a_halt_does_not_clear_while_the_hour_ahead_is_over_or_inside_the_resume_zone():
    cond = Conditions(wind_kn=5, gust_kn=8, dir_deg=300)
    calm = obs(5, 8)
    assert level(PADDLE, cond, calm, ahead=[AheadPoint("3 PM", 12, 19, 300)]) == "STOP"
    assert level(PADDLE, cond, calm, ahead=[AheadPoint("3 PM", 9, 15, 300)]) == "CAUTION"   # 14-18: holds a HALT
    assert level(PADDLE, cond, calm, ahead=[AheadPoint("3 PM", 6, 10, 300)]) == "GO"


def test_three_good_checks_in_a_row_still_needed():
    rec = {"level": "STOP", "below_runs": 0, "below_peak": "GO"}
    actions = []
    for _ in range(3):
        rec, action = advance(rec, "GO", ON)
        actions.append(action)
    assert actions == [None, None, "clear"] and rec["level"] == "GO"


# --------------------------------------------------------------------------
# 4. Lightning and NWS
# --------------------------------------------------------------------------
def test_lightning_still_closes_at_once():
    cond = Conditions(wind_kn=3, gust_kn=5, dir_deg=300)
    strike = Lightning(distance_mi=2.0, minutes_ago=3, station="WFC race dock")
    assert level(PADDLE, cond, obs(3, 5), ahead=[AheadPoint("3 PM", 3, 5, 300)], lightning=strike) == "STOP"
    assert level(SAIL, cond, obs(3, 5), ahead=[AheadPoint("3 PM", 3, 5, 300)], lightning=strike) == "STOP"


def test_thunderstorm_rain_and_visibility_from_the_model_still_count():
    calm = [AheadPoint("3 PM", 3, 5, 300)]
    assert level(SAIL, Conditions(wind_kn=3, gust_kn=5, storm=True), obs(3, 5), ahead=calm) == "STOP"
    assert level(SAIL, Conditions(wind_kn=3, gust_kn=5, precip_in_hr=0.4), obs(3, 5), ahead=calm) == "STOP"
    assert level(SAIL, Conditions(wind_kn=3, gust_kn=5, vis_mi=0.2), obs(3, 5), ahead=calm) == "STOP"


def test_only_sudden_storm_warnings_close():
    closes = ["Special Marine Warning", "Severe Thunderstorm Warning", "Tornado Warning"]
    warn_only = ["Gale Watch", "Gale Warning", "Storm Watch", "Storm Warning", "Small Craft Advisory",
                 "Tropical Storm Watch", "Tropical Storm Warning", "Hurricane Watch", "Hurricane Warning",
                 "Hurricane Force Wind Warning", "Tornado Watch", "Severe Thunderstorm Watch",
                 "Marine Weather Statement", "High Wind Warning"]
    for name in closes:
        assert classify_nws([name], ON) == (True, False), name
    for name in warn_only:
        assert classify_nws([name], ON) == (False, False), name


# --------------------------------------------------------------------------
# The whole snapshot
# --------------------------------------------------------------------------
def test_snapshot_fleet_matches_an_activity_closed_ahead():
    cond = Conditions(wind_kn=8, gust_kn=11, dir_deg=300)
    snap = assess(ON, cond, obs(8, 11), [], at(14, 10), ahead=[AheadPoint("3 PM", 13, 19, 300)])
    by = {a["id"]: a for a in snap["activities"]}
    assert by["paddle"]["level"] == "STOP" and by["sail"]["level"] == "GO"
    assert by["paddle"]["headline_reasons"] == ["Forecast: gusts 19 kn by 3 PM"]
    fleet = {f["id"]: f for f in snap["fleet"]}
    assert fleet["kayaks"]["level"] == "STOP" and fleet["paddleboards"]["level"] == "STOP"
    assert fleet["kayaks"]["reason"] == "forecast: gusts 19 kn by 3 PM"
    assert fleet["sonars"]["level"] == "GO"
    assert snap["forecast_ahead"]["points"][0]["gust_kn"] == 19


def test_snapshot_with_the_rule_off_is_what_it_always_was():
    cond = Conditions(wind_kn=20, gust_kn=30, dir_deg=300)
    a = assess(OFF, cond, obs(5, 8), ["Gale Watch"], at(14, 10))
    b = assess(OFF, cond, obs(5, 8), ["Gale Watch"], at(14, 10), ahead=[AheadPoint("3 PM", 1, 2, 300)])
    assert a == b
    assert [x["level"] for x in a["activities"]] == ["STOP", "STOP"]     # model-now still closes
    assert [f["level"] for f in a["fleet"]] == ["GO", "GO", "GO"]        # fleet panel reads the dock
    assert a["forecast_ahead"] is None
