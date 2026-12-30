# WFC Weather Monitor

Watches the wind and weather at The WaterFront Center, West Harbor, Oyster Bay, and emails staff when **kayak / SUP rentals** or **sailing programs** must **HALT** and again when they are **CLEAR**. It also sends the manager an early heads-up, adds a short-term trend outlook to every email, and sends a storm briefing a few times a year when a blow is coming that calls for securing boats and docks.

It runs on GitHub Actions every 10 minutes. There is no server to look after.

> This repository is public. Keys, tokens and email addresses live in GitHub **secrets**, never in a file.

---

## What it sends

| Email | Who gets it | When |
|---|---|---|
| **HALT** | Staff (`EMAIL_TO`) | An activity crosses a HALT line, lightning is within 10 miles, or a listed NWS warning is in force |
| **CLEAR** | Staff (`EMAIL_TO`) | Every reading has been back under the resume line for 3 runs in a row (about 30 minutes) |
| **Manager heads-up** | Manager only (`MANAGER_TO`) | The wind climbs to within reach of a HALT line. At most once every 2 hours per activity. Staff are told nothing |
| **Storm briefing** | Briefing list (`BRIEFING_TO`) | A significant storm is forecast. About once a month |

**Off season (since Dec 30 2026): every email goes to the manager only.** With `"recipients": {"manager_only": true}` in the site file, HALT, CLEAR, storm briefings, monitor-health notices and test emails all go to the `MANAGER_TO` list and to nobody else. The staff and briefing lists stay in their secrets and are used again as soon as the switch is set to `false`. Texts are not affected.
| **Conditions report** | Whoever you choose | Only when you run it by hand |

Staff only ever see two words: **HALT** and **CLEAR**. There is no "caution" for staff.

The monitor works between 7 AM and 8 PM. Overnight it resets, so a rough morning produces a fresh HALT at opening.

---

## The HALT lines

Set in `sites/wfc.json`. All in knots.

| Activity | HALT at | Resume below |
|---|---|---|
| Kayak / SUP rentals | 14 sustained, or 18 in the gusts, or 12 when the wind is offshore | 10 sustained, 14 gusts, 8 offshore |
| Sailing programs | 22 sustained, or 25 in the gusts | 16 sustained, 21 gusts |

"Offshore" means wind from 150° to 240° (SSE through WSW), which pushes paddle craft away from the launch.

**Measured wind decides, and the forecast closes one hour ahead** (`forecast_rule` in the site file):

1. While a station is reporting, the wind the stations measure is what a HALT is judged on. The forecast model's figure for right now no longer closes anything by itself.
2. If the HRRR hourly forecast shows the wind reaching an activity's HALT line within the next 60 minutes, that activity closes ahead of it. The forecast is first shifted to match what the stations read now (by at most 8 kn), so a model running high or low at the dock is corrected.
3. Reopening is unchanged: three checks in a row under the resume line, and the forecast for the hour ahead has to be under it too.
4. Nothing after closing time is judged. If the hourly forecast cannot be read, that check falls back to the model's figure for right now.

A HALT also happens for:

- **Lightning within 10 miles**, detected by the dock Tempest. Held for 30 minutes after the last close strike.
- **Rain** of 0.30 inches an hour or more.
- **Visibility** under half a mile.
- **Thunderstorms** in the forecast.
- **An NWS sudden-storm warning** while it is in force: Special Marine Warning, Severe Thunderstorm Warning or Tornado Warning. Gale, storm, tropical and hurricane alerts and every watch do not halt; they show as a warning on the website and measured wind decides.

In the site file, each `*_stop` number is the HALT line and each `*_caution` number is the hidden resume line. The gap between them stops the system flip-flopping when the wind sits right on the line.

---

## Where the readings come from

Every station that answers is used, weighted by how well it represents the harbor.

| Station | Weight | Notes |
|---|---|---|
| WFC race dock (Tempest) | 1.0 | On a pole on the floating race dock in West Harbor. Wind speed and gusts only: the dock swings on its mooring, so its direction is not used. Also the lightning sensor |
| Sagamore YC (Weather Underground) | 0.7 | A second route through WeatherLink is the backup |
| Western Long Island Sound buoy 44040 | 0.15 | Exposed water, so 2 kn is taken off. Currently offline |
| Kings Point | 0.08 | Exposed water, so 2 kn is taken off |

Sustained wind and direction are a weighted average. Direction comes from the other stations, or from the forecast if none of them is reporting. The gust figure is a weighted average too, but it is never allowed to read lower than the strongest gust at an in-harbor station. One real gust at the dock is enough.

Three forecast models (HRRR, ICON, ECMWF) supply rain, visibility, thunderstorm risk, and wind when no station is reporting. The National Weather Service supplies active alerts.

If a source goes quiet the email says so under **Data gaps**. A HALT is never lifted while a check is missing.

---

## The trend outlook

Every staff alert, manager heads-up and conditions report carries a short **Outlook, next few hours** box. It answers "which way is this heading?"

- **Wind:** building, easing or steady over the last hour, from the minute-by-minute record at the dock Tempest and Sagamore YC. Also notes a swing in direction, and whether it has turned offshore.
- **Pressure:** the change over the last 3 hours. A fast fall (3.5 mb or more) usually means stronger wind is coming.
- **Each activity:** the next 6 hours of the HRRR forecast, or up to closing time, judged against the HALT and resume lines. For example "likely to reach the HALT line around 3 PM" or "forecast drops below the resume line around 5 PM." If the stations are reading higher or lower than the model right now, the forecast is shifted by that amount first, by up to 8 kn, fading out over the window.

**The outlook is a guide. It never changes a call.** HALT and CLEAR are still decided only by live readings. If any part of the outlook cannot be worked out, that line is left out and the alert goes as normal.

Settings are under `"outlook"` in `sites/wfc.json`. Set `"enabled": false` to switch it off.

---

## The storm briefing

This is for protecting boats, moorings and docks, not for running programs. It checks six forecast models (HRRR, GFS, ECMWF, AIFS, ICON, NBM) at the dock twice a day, at 6 AM and 3 PM, and looks about three days ahead.

| Level | Triggers when |
|---|---|
| **Blow** | Gusts of 30 kn in at least 3 models, or 20 kn sustained in 60% of models for 3 hours. From the exposed directions (NNE through E) the bar is lower: gusts 25, sustained 16 |
| **Gale** | Gusts of 40 kn for 2 hours |
| **Storm** | Gusts of 50 kn for 1 hour |

An NWS High Wind, Storm, Hurricane Force Wind, Tropical Storm or Hurricane watch or warning also triggers it.

Each storm produces a **first notice**, a **day-before** email (22 to 36 hours ahead), an **update** only if the forecast gets materially worse or earlier, and a **stand-down** if it drops out of the forecast. A stand-down is only sent when the models have really dropped it: if they merely stop agreeing on the timing while two or more still reach briefing level, the system stays quiet and the day-before email says the models are split. The email gives the start, peak and end, the wind direction, an estimate of wave height in West Harbor, the current reading at the dock, and a chart of the models. Tide is not included.

Tested against the past year, these levels found 13 storms, a little over one a month.

---

## Running things by hand

Go to the **Actions** tab, pick a workflow on the left, then **Run workflow**.

| Workflow | What it does |
|---|---|
| **Conditions report (test email)** | Emails the full current picture, including the outlook. Leave "to" blank for the staff list or type one address |
| **Storm briefing (preview or backtest)** | Sends a preview briefing. Leave "Send to" blank for the briefing list, or tick "manager only". Tick "backtest" to replay the past year instead |
| **Monitor dry run** | Runs the whole check and logs the calls without emailing anyone |
| **Station check** | Lists every station side by side with its reading |
| **Tempest check**, **Sagamore check** | Tests one station |
| **Test Email**, **Test SMS** | Proves delivery works |

`WFC Weather Monitor` is the real one. It is triggered every 10 minutes by cron-job.org, because GitHub's own scheduler is unreliable.

---

## The status card

One picture of the whole system at a moment: what every station and forecast model reads, the weighted blend the monitor uses, lightning, NWS alerts, the outlook, and whether each activity is at HALT or CLEAR.

Every run of the monitor prints a line starting `STATUS_JSON` to its log, and `status_card.py` draws the card from it:

```
python status_card.py run.log card.png
```

Between 7 AM and 8 PM the newest **WFC Weather Monitor** log is at most 10 minutes old. At any hour, **Monitor dry run** does the same checks on live data, sends nothing and changes nothing, and prints the same line. Because the logs are kept, a card can also be drawn for any past run.

---

## Secrets

**Settings → Secrets and variables → Actions.**

| Secret | What it is |
|---|---|
| `EMAIL_TO` | Staff alert list, separated by commas |
| `MANAGER_TO` | Who gets the manager heads-up |
| `BRIEFING_TO` | Who gets the storm briefing |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS` | The Brevo mail account |
| `EMAIL_FROM`, `EMAIL_FROM_NAME`, `EMAIL_REPLY_TO` | How the emails are addressed |
| `TEMPEST_TOKEN` | Access token for the WFC Tempest account |
| `WU_API_KEY` | Weather Underground API key |
| `TWILIO_SID`, `TWILIO_TOKEN`, `TWILIO_FROM`, `ALERT_SMS_TO` | Optional. Text messages |
| `HEALTHCHECK_URL` | Optional. Pings an outside service so a silent failure gets noticed |

---

## Changing a number

Almost everything is in **`sites/wfc.json`**: the HALT and resume lines, operating hours, station list and weights, lightning distance, outlook and briefing settings. Open it on GitHub, click the pencil, change the number, and commit. The next run uses it.

Edit with the pencil, or upload the whole file. Do not paste from the file preview, which adds line numbers and breaks the file.

---

## Files

| File | Job |
|---|---|
| `monitor.py` | The 10-minute check: gathers readings, makes the calls, sends the emails |
| `outlook.py` | The trend outlook |
| `status_card.py` | Draws the status card from a run's log |
| `briefing.py` | The storm briefing |
| `tempest.py`, `wunderground.py`, `sagamore.py` | Station readers |
| `render_conditions.py` | Draws the wind compass graphic |
| `wxcore/` | The rules engine: limits, HALT and CLEAR logic, site settings |
| `sites/wfc.json` | Every setting for this site |
| `state.json` | The monitor's memory between runs. It updates itself |
| `.github/workflows/` | The scheduled and run-by-hand jobs |

---

## Limits of the system

This assists the call. It does not make it. Station sensors fail, forecasts miss, and the lightning distance is the sensor's own estimate. Confirm lightning by eye and ear, apply the 30-30 rule, and when the water looks worse than the email says, trust the water.

## West Harbor weather website

`site/index.html` is a phone-first page with the HALT/CLEAR calls (staff words only), the blended wind and each station, the next 12 hours, a 3-day outlook and the storm briefing status. At the end of every WFC Weather Monitor run, `site_build.py` writes `data.json` beside it and the `website` job publishes both to GitHub Pages. It reads `status.json` and `state.json`, publishes a fixed list of fields (no station error text, no emails, nothing from secrets), and never changes a call. If it fails, alerts are unaffected. Outside operating hours the monitor makes no calls, so the site build reads the stations and NWS alerts itself, for display only, and the page's wind stays current overnight (activities show as closed). If no station answers it carries over the last reading, marked as such. Air temperature is the dock station's own reading when it has one, and the harbor wave figure for right now is worked from the measured wind. Near the bottom of the page a tide graphic shows NOAA's predicted highs and lows for Oyster Bay Harbor (`tides` in the site file): the level now, the next high and low, a two-day curve and three days of times. It is for display only; tide is not part of any HALT or CLEAR call. One-time setup: Settings › Pages › Source: GitHub Actions.

**Programs** (`/programs/`): a forecast page for each recurring program's next session (wind and gusts by hour, direction, air temperature, wind chill, water temperature from the WLIS buoy, harbor waves, rain/snow). Schedules live in `sites/programs.json` (days of the week, start and end time, season, extra or skipped dates). To add a program, add it there and copy `site/programs/frostbiting/` to a folder named after its id, changing `data-program`. Advisory only.
