#!/usr/bin/env python3
"""One-off email test. Sends a single email through the same sender setup as
real alerts (SMTP_HOST/PORT/USER/PASS, EMAIL_FROM, EMAIL_TO, and optionally
EMAIL_FROM_NAME / EMAIL_REPLY_TO). Run it from the Actions tab
(Test Email -> Run workflow) to confirm the relay works and to see how the
sender looks in your inbox.
"""
import os
import smtplib
from email.mime.text import MIMEText
from email.utils import formataddr, parseaddr

DEFAULT_FROM_NAME = "WFC Weather Monitor Alert System"

host = os.environ["SMTP_HOST"]
port = int(os.environ.get("SMTP_PORT") or 587)
user = os.environ["SMTP_USER"]
pw = os.environ["SMTP_PASS"]
name_in_from, frm = parseaddr(os.environ.get("EMAIL_FROM") or user)
frm = frm or user
display = (os.environ.get("EMAIL_FROM_NAME") or name_in_from or DEFAULT_FROM_NAME).strip()
reply_to = (os.environ.get("EMAIL_REPLY_TO") or "").strip()
# Off season: with "recipients": {"manager_only": true} in the site file this
# test goes to the manager list only, like every other email (see monitor.py).
import json
from pathlib import Path
try:
    _site = json.loads((Path(__file__).resolve().parent / "sites" / "wfc.json").read_text())
except Exception:
    _site = {}
manager_only = (_site.get("recipients") or {}).get("manager_only") is True
to = [x.strip() for x in os.environ.get("MANAGER_TO" if manager_only else "EMAIL_TO", "").split(",") if x.strip()]
if not to:
    raise SystemExit("No address to send to: " + ("MANAGER_TO" if manager_only else "EMAIL_TO") + " is not set in this step.")

msg = MIMEText("WFC weather monitor — test email. The relay is working.\n\n"
               f"Sender shown as: {display} <{frm}>\n"
               + (f"Replies go to: {reply_to}\n" if reply_to else "")
               + "\nIf this landed in spam, the sending domain still needs to be "
                 "authenticated in Brevo.")
msg["Subject"] = "WFC weather monitor — test email ✅"
msg["From"] = formataddr((display, frm))
msg["To"] = ", ".join(to)
if reply_to:
    msg["Reply-To"] = reply_to

if port == 465:
    server = smtplib.SMTP_SSL(host, port, timeout=30)
else:
    server = smtplib.SMTP(host, port, timeout=30)
    server.starttls()
with server:
    server.login(user, pw)
    server.sendmail(frm, to, msg.as_string())
print(f"Sent to {len(to)} address(es)" + (" (manager list only; staff list paused)" if manager_only else "")
      + ". Check your inbox (and spam).")
