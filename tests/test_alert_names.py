"""NWS alert names the monitor keeps: no tests or exercises, nothing on the
ignore list (Jonathan, Dec 15 2026: no tsunami alerts anywhere)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import monitor      # noqa: E402


def feat(event, status="Actual"):
    return {"properties": {"event": event, "status": status}}


def test_tsunami_alerts_are_left_out_by_the_site_file():
    names = monitor.alert_names([feat("Tsunami Warning"), feat("Tsunami Advisory"), feat("Gale Watch")])
    assert names == {"Gale Watch"}


def test_tests_and_exercises_are_left_out():
    names = monitor.alert_names([feat("Special Marine Warning", "Test"), feat("Tornado Warning", "Exercise"),
                                 feat("Severe Thunderstorm Warning")], ignore=[])
    assert names == {"Severe Thunderstorm Warning"}


def test_missing_status_counts_as_actual_and_junk_is_skipped():
    names = monitor.alert_names([{"properties": {"event": "Small Craft Advisory"}}, {}, None,
                                 {"properties": {}}], ignore=[])
    assert names == {"Small Craft Advisory"}
