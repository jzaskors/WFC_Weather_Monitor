"""Off season: with recipients.manager_only on, every email goes to the
manager list and nobody else. No address is ever read from a file."""
import smtplib

import briefing
import monitor


class FakeSMTP:
    sent = []

    def __init__(self, *a, **k):
        pass

    def starttls(self):
        pass

    def login(self, *a):
        pass

    def sendmail(self, frm, to, msg):
        FakeSMTP.sent.append(list(to))

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


def setup(monkeypatch, manager_only, manager="boss@example.com"):
    FakeSMTP.sent = []
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(monitor, "MANAGER_ONLY", manager_only)
    monkeypatch.setattr(monitor, "DRY_RUN", False)
    for k, v in {"SMTP_HOST": "h", "SMTP_USER": "u@example.com", "SMTP_PASS": "p",
                 "EMAIL_TO": "staff1@example.com, staff2@example.com, boss@example.com",
                 "BRIEFING_TO": "staff1@example.com,crew@example.com"}.items():
        monkeypatch.setenv(k, v)
    if manager:
        monkeypatch.setenv("MANAGER_TO", manager)
    else:
        monkeypatch.delenv("MANAGER_TO", raising=False)
    for k in ("TWILIO_SID", "TWILIO_TOKEN", "TWILIO_FROM", "ALERT_SMS_TO"):
        monkeypatch.delenv(k, raising=False)


def test_the_site_file_has_the_switch_on_for_the_off_season():
    assert (monitor.RAW_SITE.get("recipients") or {}).get("manager_only") is True
    assert "@" not in str(monitor.RAW_SITE.get("recipients"))


def test_alerts_briefings_and_headsups_all_go_to_the_manager_only(monkeypatch):
    setup(monkeypatch, True)
    assert monitor.deliver("HALT", "sms", "text", "<p>x</p>") is True          # staff alert
    assert briefing.send("Storm briefing", "text", "<p>x</p>", None) is True   # briefing list
    assert monitor.send_manager("Heads-up", "text", "<p>x</p>", None) is True  # manager heads-up
    assert FakeSMTP.sent == [["boss@example.com"]] * 3


def test_with_the_switch_off_each_list_is_used_as_before(monkeypatch):
    setup(monkeypatch, False)
    monitor.deliver("HALT", "sms", "text", "<p>x</p>")
    assert FakeSMTP.sent == [["staff1@example.com", "staff2@example.com", "boss@example.com"]]
    briefing.send("Storm briefing", "text", "<p>x</p>", None)
    assert FakeSMTP.sent[-1] == ["staff1@example.com", "crew@example.com"]


def test_switch_on_without_a_manager_list_sends_to_nobody(monkeypatch):
    setup(monkeypatch, True, manager=None)
    assert monitor.send_email("HALT", "text", "<p>x</p>") is None
    assert FakeSMTP.sent == []            # the paused staff list is never a fallback
