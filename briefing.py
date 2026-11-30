#!/usr/bin/env python3
2
"""
3
briefing.py — the WFC storm briefing.
4

5
PURPOSE: protecting boats, docks and gear. This is NOT the go / no-go monitor
6
(monitor.py does that every 10 minutes). The briefing looks up to three days
7
ahead and emails a short heads-up when the forecast models AGREE that strong
8
wind is coming to West Harbor, or when the National Weather Service issues a
9
high-wind or storm watch or warning, so there is time to secure the moorings,
10
floats, racks and boats before it arrives.
11

12
How it decides (every number lives under "briefing" in sites/wfc.json)
13
  - Pulls the hourly forecast for the dock from every model listed there
14
    (HRRR, GFS, ECMWF, AIFS, ICON, NBM ...). These are point forecasts for
15
    West Harbor itself, not the open Sound.
16
  - An hour counts as "agreed" when at least gust_agree_count models show
17
    gusts at or above gust_kn, OR at least agree_fraction of the models show
18
    sustained wind at or above wind_kn. (Models run light on sustained wind
19
    at a sheltered harbor point; their gusts carry the storm signal.)
20
  - EXPOSED DIRECTIONS: a model that has the wind coming from one of the
21
    "exposed" directions (the east, where the docks have open water) is
22
    judged against lower numbers. Each model votes with its own direction.
23
  - Agreed hours close together form one EVENT with a start, peak and end.
24
  - LEVELS: every event has a level. Level 1 is the base rule above and has
25
    to last min_hours. Each higher level in "levels" has its own gust number
26
    and its own, shorter, minimum duration, so a brief violent squall still
27
    counts.
28
  - NWS: an active alert whose name is in "nws_triggers" (High Wind Watch,
29
    Storm Warning ...) starts a briefing on the very next run, whatever the
30
    models say. Other wind and marine alerts are listed in the email only.
31
  - Wave height in West Harbor is ESTIMATED from the forecast wind and the
32
    open-water distance (fetch) in that direction. No model resolves the
33
    harbor, so treat it as a rough guide.
34

35
What it sends for one storm
36
  - A first notice the first time the storm is agreed (or NWS triggers it).
37
  - A day-before briefing at the first scheduled check inside
38
    daybefore_hours of the start. Always, even if nothing changed: the
39
    high-resolution model only reaches 48 hours, so this is the first email
40
    built on the best data.
41
  - An update when the storm steps up a level, forecast gusts rise by
42
    update_gust_kn, the start moves update_sooner_hours earlier, or NWS
43
    goes from nothing to a watch, or from a watch to a warning.
44
  - A stand-down note if it drops out of the forecast before it arrives.
45
  Nothing is sent once the storm has started.
46

47
Ways to run it
48
  python briefing.py --due       exit 0 if a scheduled check is due now OR a
49
                                 new NWS trigger alert is out, else 1
50
  python briefing.py --auto      the real check, as described above
51
  python briefing.py --backtest  how often the rule would have fired over the
52
                                 past year, for a range of levels (no email)
53
  python briefing.py --preview   always email the current picture, marked
54
                                 PREVIEW; changes nothing
55
  python briefing.py --print     print the analysis, send nothing
56

57
State lives under the "briefing" key of state.json (monitor.py preserves it).
58
"""
59

60
from __future__ import annotations
61

62
import json
63
import math
64
import os
65
import sys
66
import time
67
from datetime import datetime, timedelta
68
from pathlib import Path
69
from typing import Optional
70
from zoneinfo import ZoneInfo
71

72
ROOT = Path(__file__).resolve().parent
73
SITE_FILE = Path(os.environ.get("SITE_FILE") or ROOT / "sites" / "wfc.json")
74
STATE_FILE = ROOT / "state.json"
75
OPEN_METEO = "https://api.open-meteo.com/v1/forecast"
76
OPEN_METEO_PAST = "https://historical-forecast-api.open-meteo.com/v1/forecast"
77

78
COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
79
           "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
80

81
NWS_ALERTS = "https://api.weather.gov/alerts/active"
82
NWS_USER_AGENT = "WFC-weather-monitor (ops@thewaterfrontcenter.org)"
83

84
DEFAULTS = {
85
    "wind_kn": 22, "gust_kn": None, "gust_agree_count": None, "min_hours": 3, "horizon_hours": 72, "agree_fraction": 0.6, "min_models": 2,
86
    "check_hours": [6, 15], "lead_hours": 6, "wave_flag_ft": 2.0, "merge_gap_hours": 3,
87
    # Level 1 is the base rule (wind_kn / gust_kn / min_hours). Its name:
88
    "level_name": "Blow",
89
    # Higher levels, weakest first: [{"name": "Gale", "gust_kn": 40, "min_hours": 2}, ...]
90
    "levels": [],
91
    # Lower numbers for wind from the exposed directions:
92
    # {"dirs": ["NNE", "NE", "ENE", "E"], "gust_kn": 25, "wind_kn": 16}
93
    "exposed": None,
94
    # Updates for a storm already briefed
95
    "update_gust_kn": 8, "update_sooner_hours": 6, "daybefore_hours": 30, "max_updates": 4,
96
    # NWS alerts that start a briefing by themselves. Exact event names.
97
    "nws_triggers": ["High Wind Watch", "High Wind Warning", "Storm Watch", "Storm Warning",
98
                     "Hurricane Force Wind Watch", "Hurricane Force Wind Warning",
99
                     "Tropical Storm Watch", "Tropical Storm Warning",
100
                     "Hurricane Watch", "Hurricane Warning"],
101
    # Other active alerts are listed in the email if their name holds one of these words.
102
    "nws_show_words": ["Wind", "Gale", "Storm", "Marine", "Small Craft", "Hurricane", "Tropical",
103
                       "Coastal Flood", "Tornado"],
104
    "models": [
105
        {"name": "HRRR", "id": "ncep_hrrr_conus"},
106
        {"name": "GFS", "id": "gfs_seamless"},
107
        {"name": "ECMWF", "id": "ecmwf_ifs025"},
108
        {"name": "AIFS", "id": "ecmwf_aifs025_single"},
109
        {"name": "ICON", "id": "icon_seamless"},
110
        {"name": "NBM", "id": "ncep_nbm_conus"},
111
    ],
112
    # Open-water distance from the docks, nautical miles, by the direction the
113
    # wind comes FROM. Estimates: correct them from local knowledge.
114
    "fetch_nm": {"N": 1.6, "NNE": 1.2, "NE": 1.5, "ENE": 2.5, "E": 1.2, "ESE": 0.5,
115
                 "SE": 0.2, "SSE": 0.2, "S": 0.1, "SSW": 0.1, "SW": 0.1, "WSW": 0.1,
116
                 "W": 0.2, "WNW": 0.3, "NW": 0.5, "NNW": 0.9},
117
    "assets": [],
118
}
119

120

121
def compass(d) -> str:
122
    return "—" if d is None else COMPASS[round((d % 360) / 22.5) % 16]
123

124

125
def load_config() -> tuple:
126
    raw = json.loads(SITE_FILE.read_text())
127
    cfg = dict(DEFAULTS)
128
    cfg.update(raw.get("briefing") or {})
129
    return raw, cfg
130

131

132
# ============================================================================
133
# Pure analysis (no network, no clock): tested offline
134
# ============================================================================
135
def circ_mean(degs: list) -> Optional[float]:
136
    vals = [d for d in degs if d is not None]
137
    if not vals:
138
        return None
139
    x = sum(math.sin(math.radians(d)) for d in vals)
140
    y = sum(math.cos(math.radians(d)) for d in vals)
141
    if abs(x) < 1e-9 and abs(y) < 1e-9:
142
        return None
143
    return math.degrees(math.atan2(x, y)) % 360
144

145

146
def median(vals: list) -> Optional[float]:
147
    v = sorted(x for x in vals if x is not None)
148
    if not v:
149
        return None
150
    n = len(v)
151
    return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2
152

153

154
def fetch_for(direction: Optional[float], fetch_nm: dict) -> float:
155
    """Fetch (nm) for a wind direction, interpolated between the 16 points."""
156
    if direction is None:
157
        return 0.0
158
    pos = (direction % 360) / 22.5
159
    i = int(math.floor(pos)) % 16
160
    frac = pos - math.floor(pos)
161
    a = float(fetch_nm.get(COMPASS[i], 0) or 0)
162
    b = float(fetch_nm.get(COMPASS[(i + 1) % 16], 0) or 0)
163
    return a + (b - a) * frac
164

165

166
def wave_ft(wind_kn: Optional[float], fetch_nm: float) -> Optional[float]:
167
    """Fetch-limited significant wave height, feet (deep-water SMB/JONSWAP
168
    growth curve). A harbor estimate from wind and fetch only: no swell, no
169
    shoaling, no reflection off bulkheads."""
170
    if wind_kn is None or wind_kn <= 0 or fetch_nm <= 0:
171
        return 0.0 if wind_kn is not None else None
172
    g, u, f = 9.81, wind_kn * 0.514444, fetch_nm * 1852.0
173
    hs = 0.0016 * u * math.sqrt(f / g)
174
    hs = min(hs, 0.2433 * u * u / g)            # fully-developed cap
175
    return hs * 3.28084
176

177

178
def level_names(cfg: dict) -> list:
179
    """Names by level number. 0 is a storm known only from an NWS alert."""
180
    return (["NWS alert", str(cfg.get("level_name") or "Blow")] +
181
            [str(l.get("name") or f"Level {i + 2}") for i, l in enumerate(cfg.get("levels") or [])])
182

183

184
def analyze(times: list, models: dict, cfg: dict) -> dict:
185
    """times: list of aware datetimes (hourly). models: {name: {"wind": [...],
186
    "gust": [...], "dir": [...]}} aligned to times, None where a model has no
187
    value. Returns the consensus series, per-model summary and agreed events."""
188
    thr, gthr = cfg.get("wind_kn"), cfg.get("gust_kn")
189
    frac, min_models = cfg["agree_fraction"], cfg["min_models"]
190
    gcount = cfg.get("gust_agree_count")
191
    ex = cfg.get("exposed") or {}
192
    ex_dirs = set(ex.get("dirs") or [])
193
    ex_w, ex_g = ex.get("wind_kn"), ex.get("gust_kn")
194
    levels = cfg.get("levels") or []
195
    names = level_names(cfg)
196
    n = len(times)
197
    cons_w, cons_g, cons_d, lo, hi, agree, covered, waves = [], [], [], [], [], [], [], []
198
    agree_w, agree_g, low_only = [], [], []
199
    lvl = [[] for _ in levels]
200

201
    def bar(base, low, d):
202
        """The number ONE model's reading is judged against: the lower one
203
        when that model has the wind coming from an exposed direction."""
204
        if low is not None and d is not None and compass(d) in ex_dirs:
205
            return low if base is None else min(base, low)
206
        return base
207

208
    def over_bar(v, base, low, d):
209
        b = bar(base, low, d)
210
        return v is not None and b is not None and v >= b
211

212
    def by_fraction(over, total):
213
        return total >= min_models and over > 0 and over >= math.ceil(total * frac - 1e-9)
214

215
    def by_count(over, total):
216
        if gcount:                               # a fixed number of models, e.g. "3 models"
217
            return over >= gcount
218
        return by_fraction(over, total)
219

220
    ms = list(models.values())
221
    for i in range(n):
222
        w = [m["wind"][i] for m in ms if m["wind"][i] is not None]
223
        g = [m["gust"][i] for m in ms if m["gust"][i] is not None]
224
        d = [m["dir"][i] for m in ms if m["wind"][i] is not None]
225
        cw, cd = median(w), circ_mean(d)
226
        cons_w.append(cw); cons_g.append(median(g)); cons_d.append(cd)
227
        lo.append(min(w) if w else None); hi.append(max(w) if w else None)
228
        covered.append(len(w))
229
        aw = by_fraction(sum(1 for m in ms if over_bar(m["wind"][i], thr, ex_w, m["dir"][i])), len(w))
230
        ag = by_count(sum(1 for m in ms if over_bar(m["gust"][i], gthr, ex_g, m["dir"][i])), len(g))
231
        # the same test without the exposed-direction allowance, to know when it made the difference
232
        base = (by_fraction(sum(1 for v in w if thr is not None and v >= thr), len(w)) or
233
                by_count(sum(1 for v in g if gthr is not None and v >= gthr), len(g)))
234
        higher = False
235
        for k, L in enumerate(levels):
236
            on = by_count(sum(1 for v in g if v >= L["gust_kn"]), len(g))
237
            lvl[k].append(on)
238
            higher = higher or on
239
        agree_w.append(aw); agree_g.append(ag); agree.append(aw or ag or higher)
240
        low_only.append((aw or ag) and not base and not higher)
241
        waves.append(wave_ft(cw, fetch_for(cd, cfg["fetch_nm"])))
242

243
    # contiguous agreed hours -> events, merging short gaps
244
    events, start = [], None
245
    for i in range(n + 1):
246
        on = i < n and agree[i]
247
        if on and start is None:
248
            start = i
249
        if not on and start is not None:
250
            events.append([start, i - 1]); start = None
251
    merged = []
252
    for ev in events:
253
        if merged and ev[0] - merged[-1][1] - 1 <= cfg["merge_gap_hours"]:
254
            merged[-1][1] = ev[1]
255
        else:
256
            merged.append(ev)
257

258
    out_events = []
259
    for a, b in merged:
260
        idx = range(a, b + 1)
261
        # Level 1 has to last (a storm, not a passing gust front). A higher
262
        # level needs fewer hours the stronger it is, and the highest one met wins.
263
        level = 1 if b - a + 1 >= cfg.get("min_hours", 1) else 0
264
        for k, L in enumerate(levels):
265
            if sum(1 for i in idx if lvl[k][i]) >= L.get("min_hours", 1):
266
                level = k + 2
267
        if level == 0:
268
            continue
269
        pk = max(idx, key=lambda i: cons_w[i] or 0)
270
        gusts = [cons_g[i] for i in idx if cons_g[i] is not None]
271
        wv = [(waves[i] or 0, i) for i in idx]
272
        top = max(max((m["wind"][i] or 0) for m in ms) for i in idx)
273
        top_g = max(max((m["gust"][i] or 0) for m in ms) for i in idx)
274
        out_events.append({
275
            "start": times[a], "end": times[b] + timedelta(hours=1), "hours": b - a + 1,
276
            "by": ("both" if any(agree_w[i] for i in idx) and any(agree_g[i] for i in idx)
277
                   else "gusts" if any(agree_g[i] for i in idx) else "sustained"),
278
            "level": level, "level_name": names[level],
279
            "low_only": all(low_only[i] for i in idx if agree[i]),
280
            "i0": a, "i1": b,
281
            "peak_kn": cons_w[pk], "peak_time": times[pk],
282
            "peak_gust_kn": max(gusts) if gusts else None,
283
            "top_model_kn": top, "top_model_gust_kn": top_g or None,
284
            "dir": circ_mean([cons_d[i] for i in idx]),
285
            "wave_ft": max(wv)[0], "wave_time": times[max(wv)[1]],
286
        })
287

288
    def model_over(m, i):
289
        return (over_bar(m["wind"][i], thr, ex_w, m["dir"][i]) or
290
                over_bar(m["gust"][i], gthr, ex_g, m["dir"][i]))
291

292
    per_model = []
293
    for name, m in models.items():
294
        w = [x for x in m["wind"] if x is not None]
295
        g = [x for x in m["gust"] if x is not None]
296
        over = [i for i in range(n) if model_over(m, i)]
297
        per_model.append({
298
            "name": name, "peak_kn": max(w) if w else None, "peak_gust_kn": max(g) if g else None,
299
            "hours_over": len(over), "first_over": times[over[0]] if over else None,
300
            "hours_covered": len(w)})
301

302
    split = [times[i] for i in range(n) if not agree[i] and any(model_over(m, i) for m in ms)]
303
    return {"times": times, "wind": cons_w, "gust": cons_g, "dir": cons_d, "lo": lo, "hi": hi,
304
            "agree": agree, "agree_wind": agree_w, "agree_gust": agree_g, "low_only": low_only,
305
            "level_flags": lvl,
306
            "covered": covered, "wave": waves, "events": out_events,
307
            "per_model": per_model, "split_hours": split,
308
            # the FIRST storm is the one to act on; later ones are listed after it
309
            "main": out_events[0] if out_events else None}
310

311

312
def secure_by(start: datetime, lead_hours: float) -> datetime:
313
    """When to have everything secured: lead_hours before onset, pulled back
314
    to 5 PM if that would land overnight (nobody secures a float at 2 AM)."""
315
    t = start - timedelta(hours=lead_hours)
316
    if t.hour < 7:
317
        t = (t - timedelta(days=1)).replace(hour=17, minute=0)
318
    elif t.hour >= 19:
319
        t = t.replace(hour=17, minute=0)
320
    return t
321

322

323
def assets_to_secure(ev: dict, an: dict, cfg: dict) -> list:
324
    """Asset lines whose trigger is met during the event. A trigger may set
325
    gust_kn, wind_kn and/or wave_ft, plus an optional list of directions."""
326
    out = []
327
    idx = range(ev["i0"], ev["i1"] + 1)
328
    for a in cfg.get("assets") or []:
329
        t = a.get("when") or {}
330
        dirs = set(t.get("dirs") or [])
331
        hit = False
332
        for i in idx:
333
            if dirs and compass(an["dir"][i]) not in dirs:
334
                continue
335
            ok = True
336
            if "wind_kn" in t and (an["wind"][i] or 0) < t["wind_kn"]: ok = False
337
            if "gust_kn" in t and (an["gust"][i] or 0) < t["gust_kn"]: ok = False
338
            if "wave_ft" in t and (an["wave"][i] or 0) < t["wave_ft"]: ok = False
339
            if ok:
340
                hit = True
341
                break
342
        if hit:
343
            out.append((a.get("label", "Asset"), a.get("action", "")))
344
    return out
345

346

347
def event_signature(ev: Optional[dict]) -> Optional[dict]:
348
    if ev is None:
349
        return None
350
    return {"start": ev["start"].isoformat(timespec="minutes"),
351
            "end": ev["end"].isoformat(timespec="minutes"), "peak": round(ev["peak_kn"] or 0),
352
            "gust": round(ev["peak_gust_kn"] or 0), "level": ev.get("level", 1)}
353

354

355
def nws_signature(alerts: list) -> Optional[dict]:
356
    """A storm known only from NWS trigger alerts (level 0): its window is theirs."""
357
    starts = [a["onset"] for a in alerts if a.get("onset")]
358
    if not starts:
359
        return None
360
    start = min(starts)
361
    ends = [a["ends"] for a in alerts if a.get("ends")]
362
    end = max(ends) if ends else start + timedelta(hours=12)
363
    return {"start": start.isoformat(timespec="minutes"), "end": max(end, start).isoformat(timespec="minutes"),
364
            "peak": 0, "gust": 0, "level": 0}
365

366

367
def _t(s) -> Optional[datetime]:
368
    try:
369
        return datetime.fromisoformat(s)
370
    except Exception:
371
        return None
372

373

374
def same_storm(prev: Optional[dict], cur: Optional[dict], slack_hours: float = 12) -> bool:
375
    """True when the storm in today's forecast is the one already briefed:
376
    the two time windows overlap, allowing for the forecast sliding a bit."""
377
    if not prev or not cur:
378
        return False
379
    ps, pe, cs, ce = _t(prev.get("start")), _t(prev.get("end")), _t(cur.get("start")), _t(cur.get("end"))
380
    if None in (ps, pe, cs, ce):
381
        return False
382
    slack = timedelta(hours=slack_hours)
383
    return cs <= pe + slack and ce >= ps - slack
384

385

386
def update_reasons(prev: dict, cur: dict, cfg: dict) -> list:
387
    """Why a storm that has already been briefed is worth another email, as
388
    short phrases. Empty = nothing has changed enough. (The NWS and
389
    day-before reasons are added by the caller: they need the clock.)"""
390
    names = level_names(cfg)
391
    name = lambda k: names[max(0, min(int(k), len(names) - 1))]
392
    out = []
393
    pl, cl = prev.get("level", 1), cur.get("level", 1)
394
    if cl > pl:
395
        if pl == 0:
396
            out.append(f"the forecast models now agree on {name(cl).lower()}-level wind at the dock")
397
        else:
398
            out.append(f"it has stepped up from {name(pl).lower()} to {name(cl).lower()} level")
399
    pg, cg = prev.get("gust"), cur.get("gust") or 0
400
    if pl >= 1 and isinstance(pg, (int, float)) and cg >= pg + cfg["update_gust_kn"]:
401
        out.append(f"forecast gusts are up from {pg:g} to {cg:g} kn")
402
    ps, cs = _t(prev.get("start")), _t(cur.get("start"))
403
    if ps is not None and cs is not None and ps - cs >= timedelta(hours=cfg["update_sooner_hours"]):
404
        out.append(f"it now starts about {round((ps - cs).total_seconds() / 3600)} hours sooner")
405
    return out
406

407

408
def in_daybefore_window(start: Optional[datetime], now: datetime, cfg: dict, slack_hours: float = 0) -> bool:
409
    """True from daybefore_hours (+ slack) ahead of the start until the start."""
410
    return (start is not None and
411
            timedelta(0) < start - now <= timedelta(hours=cfg["daybefore_hours"] + slack_hours))
412

413

414
# ============================================================================
415
# Wording
416
# ============================================================================
417
def fmt_when(t: datetime, now: datetime) -> str:
418
    """'Fri 2 AM', 'Thu noon', 'Sat midnight' — always the weekday, so an
419
    email read the next morning still means what it said."""
420
    if t.minute == 0 and t.hour == 12:
421
        hour = "noon"
422
    elif t.minute == 0 and t.hour == 0:
423
        hour = "midnight"
424
    else:
425
        hour = t.strftime("%-I %p") if t.minute == 0 else t.strftime("%-I:%M %p")
426
    return f"{t.strftime('%a')} {hour}"
427

428

429
def r(v) -> str:
430
    return "—" if v is None else f"{round(v)}"
431

432

433
def dirs_text(dirs: list) -> str:
434
    """['NNE', 'NE', 'ENE', 'E'] -> 'NNE to E'; anything not in one run is listed."""
435
    idx = sorted({COMPASS.index(d) for d in dirs if d in COMPASS})
436
    if not idx:
437
        return ""
438
    if len(idx) == 1:
439
        return COMPASS[idx[0]]
440
    for k in range(len(idx)):                    # try each as the start of one clockwise run
441
        run = idx[k:] + idx[:k]
442
        if all((run[j + 1] - run[j]) % 16 == 1 for j in range(len(run) - 1)):
443
            return f"{COMPASS[run[0]]} to {COMPASS[run[-1]]}"
444
    return ", ".join(COMPASS[i] for i in idx)
445

446

447
def level_text(cfg: dict) -> str:
448
    """The base (level 1) rule in words."""
449
    parts = []
450
    if cfg.get("gust_kn") is not None:
451
        n = cfg.get("gust_agree_count")
452
        parts.append(f"gusts {cfg['gust_kn']:g}+ kn" + (f" in at least {n} models" if n else ""))
453
    if cfg.get("wind_kn") is not None:
454
        parts.append(f"{cfg['wind_kn']:g}+ kn sustained")
455
    text = " or ".join(parts)
456
    low = exposed_text(cfg)
457
    if low:
458
        text += f" ({low})"
459
    return text
460

461

462
def exposed_text(cfg: dict) -> str:
463
    """'gusts 25+ kn or 16+ kn sustained when the wind is from the NNE to E', or ''."""
464
    ex = cfg.get("exposed") or {}
465
    low = []
466
    if ex.get("gust_kn") is not None:
467
        low.append(f"gusts {ex['gust_kn']:g}+ kn")
468
    if ex.get("wind_kn") is not None:
469
        low.append(f"{ex['wind_kn']:g}+ kn sustained")
470
    where = dirs_text(ex.get("dirs") or [])
471
    if not low or not where:
472
        return ""
473
    return f"{' or '.join(low)} when the wind is from the {where}"
474

475

476
def gust_range(ev: dict) -> str:
477
    """'gusts 38 to 49 kn': the middle of the models to the strongest one."""
478
    mid, top = ev.get("peak_gust_kn"), ev.get("top_model_gust_kn")
479
    if mid is None and top is None:
480
        return ""
481
    if mid is None or top is None or round(top) <= round(mid):
482
        return f"gusts near {r(mid if mid is not None else top)} kn"
483
    return f"gusts {r(mid)} to {r(top)} kn"
484

485

486
def current_line(cur: Optional[dict], an: dict) -> str:
487
    """One bullet: what the WFC dock station reads right now, next to what
488
    the models have for this hour."""
489
    if not cur:
490
        return ""
491
    if cur.get("error"):
492
        return f"Right now at the WFC dock: station not reporting ({cur['error']})."
493
    gust = f", gusting {r(cur['gust_kn'])}" if cur.get("gust_kn") is not None else ""
494
    line = (f"Right now at the WFC dock: {r(cur['wind_kn'])} kn{gust} from the {compass(cur.get('dir'))} "
495
            f"(station reading, {round(cur.get('age_min', 0))} min ago).")
496
    if an["wind"] and an["wind"][0] is not None:
497
        mg = f", gusts {r(an['gust'][0])}" if an["gust"][0] is not None else ""
498
        line += f" The models have {r(an['wind'][0])} kn{mg} for this hour."
499
    return line
500

501

502
def build_bullets(an: dict, cfg: dict, now: datetime) -> tuple:
503
    """(headline, [bullet, ...]) for the first storm, or a quiet summary."""
504
    ev, level = an["main"], level_text(cfg)
505
    n_models = len(an["per_model"])
506
    if ev is None:
507
        peak = max((x for x in an["wind"] if x is not None), default=None)
508
        i = an["wind"].index(peak) if peak is not None else None
509
        head = f"No storm-level wind agreed for West Harbor in the next {cfg['horizon_hours']} hours"
510
        bullets = []
511
        if peak is not None:
512
            gmax = max((g for g in an["gust"] if g is not None), default=None)
513
            gtxt = f", gusts to {r(gmax)}" if gmax is not None else ""
514
            bullets.append(f"Strongest wind the models agree on: {r(peak)} kn sustained{gtxt}, from the "
515
                           f"{compass(an['dir'][i])}, {fmt_when(an['times'][i], now)}.")
516
        bullets.append(f"Briefing level is {level}, for at least {cfg['min_hours']} hours.")
517
        lone = [m for m in an["per_model"] if m["hours_over"]]
518
        if lone:
519
            bullets.append("Not agreed, but some models reach briefing level: " +
520
                           ", ".join(m["name"] for m in lone) + f" ({len(lone)} of {n_models}).")
521
        return head, bullets
522

523
    over = [m for m in an["per_model"] if m["hours_over"]]
524
    under = [m for m in an["per_model"] if not m["hours_over"]]
525
    d = compass(ev["dir"])
526
    grange = gust_range(ev)
527
    head = (f"{ev['level_name']}: {d} wind in West Harbor, {fmt_when(ev['start'], now)} to "
528
            f"{fmt_when(ev['end'], now)}" + (f", {grange}" if grange else ""))
529
    sb = secure_by(ev["start"], cfg["lead_hours"])
530
    mid = f"{r(ev['peak_kn'])} kn sustained" + (f", gusts {r(ev['peak_gust_kn'])}" if ev["peak_gust_kn"] else "")
531
    top = f"{r(ev['top_model_kn'])} kn sustained" + (f", gusts {r(ev['top_model_gust_kn'])}"
532
                                                       if ev["top_model_gust_kn"] else "")
533
    n = cfg.get("gust_agree_count")
534
    who = f"at least {n} models show" if n else "most models show"
535
    levels = cfg.get("levels") or []
536
    if ev["level"] >= 2 and ev["level"] - 2 < len(levels):
537
        why = f"{who} gusts of {levels[ev['level'] - 2]['gust_kn']:g} kn or more"
538
    elif ev.get("low_only") and exposed_text(cfg):
539
        why = f"it meets the lower bar for the exposed side, {exposed_text(cfg)}"
540
    else:
541
        why = f"it meets {level_text(cfg).split(' (')[0]}"
542
    bullets = [
543
        f"What: {d} wind at the dock. Middle of the models: {mid}. Strongest model: {top}. "
544
        f"Plan for the strongest.",
545
        f"Level: {ev['level_name']}, because {why}.",
546
        f"Starts: {fmt_when(ev['start'], now)} (first hour the models agree on it).",
547
        f"Peaks: {fmt_when(ev['peak_time'], now)}.",
548
        f"Ends: {fmt_when(ev['end'], now)}, after about {ev['hours']} hours.",
549
    ]
550
    wave = ev["wave_ft"]
551
    if wave is not None:
552
        flag = " That is above your flag level." if wave >= cfg["wave_flag_ft"] else ""
553
        bullets.append(f"Waves in West Harbor: about {wave:.1f} ft at the peak, estimated from wind and "
554
                       f"open water to the {d}.{flag}")
555
    agree = f"Model agreement: {len(over)} of {n_models} models reach briefing level"
556
    if under:
557
        agree += "; " + ", ".join(
558
            f"{m['name']} tops out at {r(m['peak_kn'])} kn" +
559
            (f", gusts {r(m['peak_gust_kn'])}" if m["peak_gust_kn"] is not None else "") for m in under)
560
    bullets.append(agree + ".")
561
    if sb > now:
562
        bullets.append(f"Have everything secured by {fmt_when(sb, now)}.")
563
    else:
564
        bullets.append("Onset is close: secure what you can now.")
565
    if len(an["events"]) > 1:
566
        others = [e for e in an["events"] if e is not ev]
567
        bullets.append("After that: " + "; ".join(
568
            f"another spell ({e['level_name'].lower()} level) {fmt_when(e['start'], now)} to "
569
            f"{fmt_when(e['end'], now)}, {gust_range(e) or 'peaking near ' + r(e['peak_kn']) + ' kn'}"
570
            for e in others) + ".")
571
    return head, bullets
572

573

574
# ============================================================================
575
# Graphic
576
# ============================================================================
577
def render_png(an: dict, cfg: dict, now: datetime, headline: str, tag: str = "",
578
               cur: Optional[dict] = None) -> Optional[bytes]:
579
    try:
580
        import io
581
        import matplotlib
582
        matplotlib.use("Agg")
583
        import matplotlib.pyplot as plt
584
        from matplotlib.patches import Rectangle
585
    except Exception as e:
586
        print(f"graphic skipped (matplotlib unavailable: {e})")
587
        return None
588

589
    NAVY, RED, MIST = "#071D49", "#C10016", "#C0CFD7"
590
    INK, MUTED, GRID, BG = "#14212b", "#5a6b78", "#e3e8ec", "#ffffff"
591
    WIND, GUST, BAND, WAVE = "#1a66ad", "#cf6310", "#d5e3ef", "#7fa8c9"
592
    times, thr, gthr = an["times"], cfg.get("wind_kn"), cfg.get("gust_kn")
593
    x = [(t - times[0]).total_seconds() / 3600 for t in times]
594
    num = lambda s: [float("nan") if v is None else v for v in s]
595

596
    fig = plt.figure(figsize=(8, 6.4), dpi=150, facecolor=BG)
597
    gs = fig.add_gridspec(3, 1, height_ratios=[0.55, 3.0, 1.15], hspace=0.34,
598
                          left=0.08, right=0.975, top=0.985, bottom=0.085)
599

600
    ax = fig.add_subplot(gs[0]); ax.axis("off"); ax.set_xlim(0, 1); ax.set_ylim(0, 1)
601
    ax.add_patch(Rectangle((0, 0), 1, 1, color=NAVY, transform=ax.transAxes, clip_on=False))
602
    ax.add_patch(Rectangle((0, 0), 0.012, 1, color=RED, transform=ax.transAxes, clip_on=False))
603
    ax.text(0.035, 0.66, "WFC STORM BRIEFING", color="#ffffff", fontsize=14, fontweight="bold", va="center")
604
    ax.text(0.035, 0.26, headline[:98], color="#dfe7ee", fontsize=8.4, va="center")
605
    if tag:
606
        ax.text(0.965, 0.66, tag, color="#ffd9a8", fontsize=10, fontweight="bold", va="center", ha="right")
607

608
    ax = fig.add_subplot(gs[1]); ax.set_facecolor(BG)
609
    top_val = max([v for v in an["hi"] + an["gust"] if v is not None] + [(gthr or thr or 20) + 6])
610
    ymax = math.ceil((top_val + 5) / 5) * 5
611
    ax.set_xlim(x[0], x[-1]); ax.set_ylim(0, ymax)
612
    for ev in an["events"]:
613
        ax.axvspan(x[ev["i0"]], x[ev["i1"]] + 1, color="#fbeaea", zorder=0)
614
        ax.text((x[ev["i0"]] + x[ev["i1"]] + 1) / 2, ymax * 0.985,
615
                f"{str(ev.get('level_name') or 'storm').upper()} WINDOW", color=RED,
616
                fontsize=7.2, fontweight="bold", ha="center", va="top")
617
    for y in range(10, int(ymax), 10):
618
        ax.axhline(y, color=GRID, lw=0.8, zorder=1)
619
    ax.fill_between(x, num(an["lo"]), num(an["hi"]), color=BAND, zorder=2, lw=0)
620
    ax.plot(x, num(an["gust"]), color=GUST, lw=1.6, ls=(0, (4, 2)), zorder=4)
621
    ax.plot(x, num(an["wind"]), color=WIND, lw=2.2, zorder=5)
622
    if thr is not None:
623
        ax.axhline(thr, color=INK, lw=0.9, ls=(0, (5, 3)), zorder=3)
624
        ax.text(x[-1] - 0.4, thr + ymax * 0.012, f"Briefing level: {thr:g} kn sustained", color=INK,
625
                fontsize=7.2, ha="right", va="bottom")
626
    if gthr is not None:
627
        ax.axhline(gthr, color=INK, lw=0.9, ls=(0, (1.5, 2.5)), zorder=3)
628
        ax.text(x[-1] - 0.4, gthr + ymax * 0.012, f"Briefing level: {gthr:g} kn gusts", color=INK,
629
                fontsize=7.2, ha="right", va="bottom")
630
    for L in cfg.get("levels") or []:            # the higher levels, where the chart reaches them
631
        if L.get("gust_kn") is not None and L["gust_kn"] < ymax:
632
            ax.axhline(L["gust_kn"], color=RED, lw=0.7, ls=(0, (1.5, 2.5)), zorder=3)
633
            ax.text(x[-1] - 0.4, L["gust_kn"] + ymax * 0.012,
634
                    f"{L.get('name', 'Level')}: {L['gust_kn']:g} kn gusts", color=RED,
635
                    fontsize=7.2, ha="right", va="bottom")
636
    # what the dock station reads right now, at the left edge
637
    if cur and not cur.get("error") and cur.get("wind_kn") is not None:
638
        ax.plot([x[0]], [cur["wind_kn"]], "o", ms=7, mfc=BG, mec=WIND, mew=2, zorder=7, clip_on=False)
639
        label = f"Dock now: {r(cur['wind_kn'])} kn"
640
        if cur.get("gust_kn") is not None:
641
            ax.plot([x[0]], [cur["gust_kn"]], "D", ms=6, mfc=BG, mec=GUST, mew=2, zorder=7, clip_on=False)
642
            label += f", gust {r(cur['gust_kn'])}"
643
        ax.annotate(label, xy=(x[0], max(cur["wind_kn"], cur.get("gust_kn") or 0)),
644
                    xytext=(8, 10), textcoords="offset points", color=INK, fontsize=7.4, fontweight="bold",
645
                    va="bottom", ha="left", zorder=8,
646
                    bbox=dict(boxstyle="round,pad=0.25", fc=BG, ec=MIST, lw=0.8))
647
    # day dividers and labels
648
    ticks, labels = [], []
649
    for xi, t in zip(x, times):
650
        if t.hour == 0:
651
            ax.axvline(xi, color=MIST, lw=1.0, zorder=1)
652
        if t.hour % 6 == 0:
653
            ticks.append(xi)
654
            labels.append(t.strftime("%a\n12 AM") if t.hour == 0 else t.strftime("%-I %p"))
655
    ax.set_xticks(ticks); ax.set_xticklabels(labels, fontsize=7.4, color=INK)
656
    ax.set_yticks(range(0, int(ymax) + 1, 10))
657
    ax.set_yticklabels([f"{v}" if v < ymax - 9 else f"{v} kn" for v in range(0, int(ymax) + 1, 10)],
658
                       fontsize=7.4, color=MUTED)
659
    ax.tick_params(length=0)
660
    for s in ax.spines.values():
661
        s.set_visible(False)
662
    # direction arrows every 6 hours (arrow points where the wind is going)
663
    for xi, t, d in zip(x, times, an["dir"]):
664
        if t.hour % 6 == 3 and d is not None and x[0] + 1 < xi < x[-1] - 1:
665
            to = math.radians((d + 180) % 360)
666
            L = (x[-1] - x[0]) * 0.016
667
            dx, dy = math.sin(to) * L, math.cos(to) * L * (ymax / (x[-1] - x[0])) * 2.3
668
            ax.annotate("", xy=(xi + dx, ymax * 0.085 + dy), xytext=(xi - dx, ymax * 0.085 - dy),
669
                        arrowprops=dict(arrowstyle="-|>", color=NAVY, lw=1.1, mutation_scale=8), zorder=6)
670
            ax.text(xi, ymax * 0.008, compass(d), color=MUTED, fontsize=6.4, ha="center", va="bottom", zorder=6)
671
    ax.text(0.0, 1.085, "WIND IN WEST HARBOR", color=NAVY, fontsize=8.6, fontweight="bold",
672
            va="bottom", transform=ax.transAxes)
673
    key = [(WIND, "sustained, model consensus", "-"), (GUST, "gusts, model consensus", (0, (4, 2)))]
674
    for i, (c, lab, ls) in enumerate(key):
675
        x0 = 0.0 + i * 0.3
676
        ax.plot([x0, x0 + 0.035], [1.035, 1.035], color=c, lw=2, ls=ls, transform=ax.transAxes, clip_on=False)
677
        ax.text(x0 + 0.045, 1.035, lab, color=INK, fontsize=7.2, va="center", transform=ax.transAxes)
678
    ax.add_patch(Rectangle((0.6, 1.02), 0.035, 0.03, color=BAND, transform=ax.transAxes, clip_on=False))
679
    ax.text(0.645, 1.035, "range across all models", color=INK, fontsize=7.2, va="center", transform=ax.transAxes)
680

681
    ax = fig.add_subplot(gs[2]); ax.set_facecolor(BG)
682
    wv = num(an["wave"])
683
    wmax = max([v for v in an["wave"] if v is not None] + [cfg["wave_flag_ft"] + 0.5])
684
    ax.set_xlim(x[0], x[-1]); ax.set_ylim(0, math.ceil(wmax + 0.6))
685
    for ev in an["events"]:
686
        ax.axvspan(x[ev["i0"]], x[ev["i1"]] + 1, color="#fbeaea", zorder=0)
687
    ax.fill_between(x, 0, wv, color=WAVE, zorder=2, lw=0)
688
    ax.axhline(cfg["wave_flag_ft"], color=INK, lw=0.9, ls=(0, (5, 3)), zorder=3)
689
    ax.text(x[-1] - 0.4, cfg["wave_flag_ft"] + 0.06, f"Flag level: {cfg['wave_flag_ft']:g} ft", color=INK,
690
            fontsize=7.2, ha="right", va="bottom")
691
    for xi, t in zip(x, times):
692
        if t.hour == 0:
693
            ax.axvline(xi, color=MIST, lw=1.0, zorder=1)
694
    ax.set_xticks(ticks); ax.set_xticklabels([l.split("\n")[-1] for l in labels], fontsize=7.4, color=INK)
695
    yt = list(range(0, int(math.ceil(wmax + 0.6)) + 1))
696
    ax.set_yticks(yt); ax.set_yticklabels([f"{v}" if v != yt[-1] else f"{v} ft" for v in yt], fontsize=7.4, color=MUTED)
697
    ax.tick_params(length=0)
698
    for s in ax.spines.values():
699
        s.set_visible(False)
700
    ax.text(0.0, 1.06, "WAVE HEIGHT IN WEST HARBOR", color=NAVY, fontsize=8.6, fontweight="bold",
701
            va="bottom", transform=ax.transAxes)
702
    ax.text(0.36, 1.07, "rough estimate from forecast wind and open-water distance", color=MUTED,
703
            fontsize=7.2, va="bottom", transform=ax.transAxes)
704
    fig.text(0.08, 0.02, f"Point forecasts for the WFC dock from {len(an['per_model'])} models. "
705
             f"Prepared {now.strftime('%a %b %-d, %-I:%M %p')}.", color=MUTED, fontsize=6.8, va="bottom")
706
    buf = io.BytesIO()
707
    fig.savefig(buf, format="png", facecolor=BG)
708
    plt.close(fig)
709
    return buf.getvalue()
710

711

712
# ============================================================================
713
# Email body
714
# ============================================================================
715
def esc(s) -> str:
716
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
717

718

719
def build_email(headline, bullets, assets, an, cfg, now, has_image, note="") -> tuple:
720
    rows = [(m["name"], r(m["peak_kn"]), r(m["peak_gust_kn"]),
721
             f"{m['hours_over']} h" if m["hours_over"] else "none",
722
             fmt_when(m["first_over"], now) if m["first_over"] else "—") for m in an["per_model"]]
723
    text = headline + "\n\n" + "\n".join(f"  • {b}" for b in bullets)
724
    if assets:
725
        text += "\n\nSecure before it arrives:\n" + "\n".join(f"  [ ] {l}: {a}" for l, a in assets)
726
    text += "\n\nModel by model (peak sustained / peak gust / hours at briefing level / first hour):\n"
727
    text += "\n".join(f"  {n:<6} {p:>3} kn / {g:>3} kn / {h:>5} / {f}" for n, p, g, h, f in rows)
728
    if note:
729
        text += "\n\n" + note
730
    text += ("\n\nAutomated briefing from public forecast models for the WFC dock. It is a planning "
731
             "aid, not a forecaster: check the marine forecast before relying on it.")
732

733
    h = ['<div style="font-family:Arial,Helvetica,sans-serif;font-size:15px;color:#222;line-height:1.5;max-width:640px">',
734
         f'<p style="margin:0 0 10px;font-size:17px"><b>{esc(headline)}</b></p>',
735
         '<ul style="margin:0 0 14px;padding-left:20px">' + "".join(f"<li>{esc(b)}</li>" for b in bullets) + "</ul>"]
736
    if has_image:
737
        h.append('<img src="cid:conditions" width="640" alt="Forecast wind and estimated wave height in West Harbor" '
738
                 'style="width:100%;max-width:640px;height:auto;border:1px solid #ddd;border-radius:6px;margin:4px 0 10px">')
739
    if assets:
740
        h.append('<p style="margin:10px 0 4px"><b>Secure before it arrives</b></p>'
741
                 '<table cellpadding="0" cellspacing="0" style="border-collapse:collapse;width:100%;font-size:14px">' +
742
                 "".join(f'<tr><td style="padding:6px 8px;border-top:1px solid #e3e8ec;white-space:nowrap;'
743
                         f'vertical-align:top"><b>{esc(l)}</b></td><td style="padding:6px 8px;border-top:1px solid #e3e8ec">'
744
                         f'{esc(a)}</td></tr>' for l, a in assets) + "</table>")
745
    h.append('<p style="margin:14px 0 4px"><b>Model by model</b></p>'
746
             '<table cellpadding="0" cellspacing="0" style="border-collapse:collapse;font-size:13px">'
747
             '<tr style="color:#555"><td style="padding:4px 10px 4px 0">Model</td><td style="padding:4px 10px">Peak sustained</td>'
748
             '<td style="padding:4px 10px">Peak gust</td><td style="padding:4px 10px">Hours at briefing level</td>'
749
             '<td style="padding:4px 10px">First hour</td></tr>' +
750
             "".join(f'<tr><td style="padding:4px 10px 4px 0;border-top:1px solid #e3e8ec"><b>{esc(n)}</b></td>'
751
                     f'<td style="padding:4px 10px;border-top:1px solid #e3e8ec">{esc(p)} kn</td>'
752
                     f'<td style="padding:4px 10px;border-top:1px solid #e3e8ec">{esc(g)} kn</td>'
753
                     f'<td style="padding:4px 10px;border-top:1px solid #e3e8ec">{esc(hh)}</td>'
754
                     f'<td style="padding:4px 10px;border-top:1px solid #e3e8ec">{esc(f)}</td></tr>'
755
                     for n, p, g, hh, f in rows) + "</table>")
756
    if note:
757
        h.append(f'<p style="margin:12px 0 4px;padding:8px 10px;background:#fff4e5;border-left:4px solid #b87400;'
758
                 f'font-size:13px">{esc(note)}</p>')
759
    h.append('<p style="margin:14px 0 0;font-size:12px;color:#777;border-top:1px solid #eee;padding-top:8px">'
760
             'Automated briefing from public forecast models for the WFC dock. It is a planning aid, not a '
761
             'forecaster: check the marine forecast before relying on it.</p></div>')
762
    return text, "".join(h)
763

764

765
# ============================================================================
766
# Fetching
767
# ============================================================================
768
def _col(hourly: dict, base: str) -> list:
769
    if isinstance(hourly.get(base), list):
770
        return hourly[base]
771
    for k, v in hourly.items():
772
        if k.startswith(base + "_") and isinstance(v, list):
773
            return v
774
    return []
775

776

777
def fetch_models(raw_site: dict, cfg: dict, now: datetime) -> tuple:
778
    """(times, {name: series}, [(name, why failed), ...])"""
779
    import requests
780
    tz = ZoneInfo(raw_site["timezone"])
781
    start = now.replace(minute=0, second=0, microsecond=0)
782
    times = [start + timedelta(hours=i) for i in range(int(cfg["horizon_hours"]) + 1)]
783
    index = {t.strftime("%Y-%m-%dT%H:%M"): i for i, t in enumerate(times)}
784
    days = min(16, int(cfg["horizon_hours"]) // 24 + 2)
785
    models, failed = {}, []
786
    for m in cfg["models"]:
787
        params = {"latitude": raw_site["location"]["lat"], "longitude": raw_site["location"]["lon"],
788
                  "hourly": "wind_speed_10m,wind_gusts_10m,wind_direction_10m",
789
                  "wind_speed_unit": "kn", "timezone": raw_site["timezone"],
790
                  "forecast_days": days, "models": m["id"]}
791
        try:
792
            resp = None
793
            for attempt in (1, 2):
794
                try:
795
                    resp = requests.get(OPEN_METEO, params=params, timeout=25,
796
                                        headers={"User-Agent": "WFC-weather-monitor briefing"})
797
                    if resp.status_code < 500:
798
                        break
799
                except requests.RequestException:
800
                    if attempt == 2:
801
                        raise
802
                time.sleep(3)
803
            if resp.status_code != 200:
804
                reason = ""
805
                try:
806
                    reason = (resp.json() or {}).get("reason", "")
807
                except Exception:
808
                    pass
809
                raise RuntimeError(f"HTTP {resp.status_code} {reason}".strip())
810
            hourly = (resp.json() or {}).get("hourly") or {}
811
            ts = hourly.get("time") or []
812
            w, g, d = _col(hourly, "wind_speed_10m"), _col(hourly, "wind_gusts_10m"), _col(hourly, "wind_direction_10m")
813
            series = {"wind": [None] * len(times), "gust": [None] * len(times), "dir": [None] * len(times)}
814
            for j, stamp in enumerate(ts):
815
                i = index.get(stamp)
816
                if i is None:
817
                    continue
818
                series["wind"][i] = w[j] if j < len(w) else None
819
                series["gust"][i] = g[j] if j < len(g) else None
820
                series["dir"][i] = d[j] if j < len(d) else None
821
            if not any(v is not None for v in series["wind"]):
822
                raise RuntimeError("no wind values in the forecast window")
823
            models[m["name"]] = series
824
        except Exception as e:
825
            failed.append((m["name"], f"{type(e).__name__}: {e}"[:140]))
826
            print(f"briefing: model {m['name']} unavailable: {e}")
827
    return times, models, failed
828

829

830
# ============================================================================
831
# Backtest: how often would this rule have fired?
832
# ============================================================================
833
def fetch_history(raw_site: dict, cfg: dict, days: int, today: datetime) -> tuple:
834
    """Hourly model data for the past `days` days from Open-Meteo's archive of
835
    past forecasts. (times, {name: series}, [(name, why), ...])"""
836
    import requests
837
    tz = ZoneInfo(raw_site["timezone"])
838
    end = (today - timedelta(days=1)).date()
839
    start = end - timedelta(days=days - 1)
840
    first = datetime(start.year, start.month, start.day, tzinfo=tz)
841
    times = [first + timedelta(hours=i) for i in range(days * 24)]
842
    index = {t.strftime("%Y-%m-%dT%H:%M"): i for i, t in enumerate(times)}
843
    models, failed = {}, []
844
    for m in cfg["models"]:
845
        params = {"latitude": raw_site["location"]["lat"], "longitude": raw_site["location"]["lon"],
846
                  "hourly": "wind_speed_10m,wind_gusts_10m,wind_direction_10m",
847
                  "wind_speed_unit": "kn", "timezone": raw_site["timezone"],
848
                  "start_date": start.isoformat(), "end_date": end.isoformat(), "models": m["id"]}
849
        try:
850
            resp = requests.get(OPEN_METEO_PAST, params=params, timeout=90,
851
                                headers={"User-Agent": "WFC-weather-monitor briefing"})
852
            if resp.status_code != 200:
853
                reason = ""
854
                try:
855
                    reason = (resp.json() or {}).get("reason", "")
856
                except Exception:
857
                    pass
858
                raise RuntimeError(f"HTTP {resp.status_code} {reason}".strip())
859
            hourly = (resp.json() or {}).get("hourly") or {}
860
            ts = hourly.get("time") or []
861
            w, g, d = _col(hourly, "wind_speed_10m"), _col(hourly, "wind_gusts_10m"), _col(hourly, "wind_direction_10m")
862
            series = {"wind": [None] * len(times), "gust": [None] * len(times), "dir": [None] * len(times)}
863
            for j, stamp in enumerate(ts):
864
                i = index.get(stamp)
865
                if i is None:
866
                    continue
867
                series["wind"][i] = w[j] if j < len(w) else None
868
                series["gust"][i] = g[j] if j < len(g) else None
869
                series["dir"][i] = d[j] if j < len(d) else None
870
            have = sum(1 for v in series["wind"] if v is not None)
871
            if have < 24:
872
                raise RuntimeError("no archived data for this model")
873
            models[m["name"]] = series
874
            print(f"  {m['name']:<6} {have / 24:.0f} days of data")
875
        except Exception as e:
876
            failed.append((m["name"], f"{type(e).__name__}: {e}"[:140]))
877
            print(f"  {m['name']:<6} unavailable ({e})")
878
    return times, models, failed
879

880

881
def runs(flags: list, min_hours: int, gap: int) -> list:
882
    """[(first index, last index), ...] for runs of True at least min_hours
883
    long, after merging runs separated by `gap` hours or less."""
884
    out, start = [], None
885
    for i in range(len(flags) + 1):
886
        on = i < len(flags) and flags[i]
887
        if on and start is None:
888
            start = i
889
        if not on and start is not None:
890
            out.append([start, i - 1]); start = None
891
    out = [r_ for r_ in out if r_[1] - r_[0] + 1 >= min_hours]
892
    merged = []
893
    for a, b in out:
894
        if merged and a - merged[-1][1] - 1 <= gap:
895
            merged[-1][1] = b
896
        else:
897
            merged.append([a, b])
898
    return [tuple(m) for m in merged]
899

900

901
def backtest(raw_site: dict, cfg: dict, now: datetime, days: int = 365) -> int:
902
    print(f"Backtest: the past {days} days at the WFC dock, hour by hour.\n"
903
          f"A storm = at least {cfg['min_hours']} hours where {cfg['agree_fraction']:.0%} or more of the "
904
          f"models are at or above the level. Storms less than a day apart count as one.\n")
905
    print("Models:")
906
    times, models, failed = fetch_history(raw_site, cfg, days, now)
907
    if len(models) < cfg["min_models"]:
908
        print("\nNot enough models answered to run the backtest.")
909
        return 1
910
    months = days / 30.44
911
    DAY = 24
912

913
    def storms_for(wind_kn, gust_kn):
914
        c = dict(cfg, wind_kn=wind_kn, gust_kn=gust_kn, merge_gap_hours=0, min_hours=1,
915
                 exposed=None, levels=[])
916
        a = analyze(times, models, c)
917
        return a, runs(a["agree"], cfg["min_hours"], DAY)
918

919
    print("\nSUSTAINED WIND only. Target: one or two storms a month.")
920
    print(f"  {'Level':>8}  {'Storms':>7}  {'Per month':>10}")
921
    for level in (10, 12, 14, 16, 18, 20, 22, 24, 26):
922
        _, st = storms_for(level, None)
923
        print(f"  {level:>5} kn  {len(st):>7}  {len(st) / months:>10.1f}")
924

925
    print("\nGUSTS only:")
926
    print(f"  {'Level':>8}  {'Storms':>7}  {'Per month':>10}")
927
    by_gust = {}
928
    for level in (22, 24, 26, 28, 30, 32, 34, 36, 40):
929
        a, st = storms_for(None, level)
930
        by_gust[level] = (a, st)
931
        print(f"  {level:>5} kn  {len(st):>7}  {len(st) / months:>10.1f}")
932

933
    # The rule exactly as the settings file has it: exposed directions, levels and all.
934
    full = analyze(times, models, cfg)
935
    storms = []
936
    for e in full["events"]:
937
        if storms and e["start"] - storms[-1]["end"] < timedelta(hours=DAY):
938
            s_ = storms[-1]                      # less than a day apart: one storm
939
            s_["end"], s_["i1"] = e["end"], e["i1"]
940
            s_["level"] = max(s_["level"], e["level"])
941
            s_["low_only"] = s_["low_only"] and e["low_only"]
942
        else:
943
            storms.append(dict(e))
944
    names = level_names(cfg)
945
    print(f"\nTHE RULE AS SET ({level_text(cfg)}): {len(storms)} storms, {len(storms) / months:.1f} a month")
946
    for k in range(1, len(names)):
947
        cnt = sum(1 for s_ in storms if s_["level"] == k)
948
        print(f"  {names[k]:<8} {cnt:>3}  ({cnt / months:.1f} a month)")
949
    low = sum(1 for s_ in storms if s_["low_only"])
950
    if exposed_text(cfg):
951
        print(f"  {low} of the {len(storms)} count only because of the lower bar for the exposed side.")
952
    print("\nEvery storm under the rule as set (middle of the models / strongest model):")
953
    for s_ in storms:
954
        idx = range(s_["i0"], s_["i1"] + 1)
955
        pk = max(idx, key=lambda i: full["gust"][i] or 0)
956
        gmid = max((full["gust"][i] or 0) for i in idx)
957
        gtop = max(max((m["gust"][i] or 0) for m in models.values()) for i in idx)
958
        wmid = max((full["wind"][i] or 0) for i in idx)
959
        print(f"  {s_['start']:%a %b %d %Y}  {names[s_['level']]:<6} {(s_['end'] - s_['start']).total_seconds() / 3600:>3.0f} h  "
960
              f"{r(wmid)} kn sustained, gusts {r(gmid)} / {r(gtop)} kn, {compass(full['dir'][pk])}"
961
              + ("   <- exposed-side bar only" if s_["low_only"] else ""))
962
    if not storms:
963
        print("  none")
964

965
    an, mine = storms_for(cfg.get("wind_kn"), cfg.get("gust_kn"))
966
    print(f"\nBASE LEVEL ONLY, without the exposed-side bar or the higher levels: "
967
          f"{len(mine)} storms, {len(mine) / months:.1f} a month")
968

969
    def describe(a, b):
970
        idx = range(a, b + 1)
971
        pk = max(idx, key=lambda i: an["wind"][i] or 0)
972
        gust = max((an["gust"][i] or 0) for i in idx)
973
        return (f"  {times[a]:%a %b %d %Y}  {b - a + 1:>3} h  peak {r(an['wind'][pk])} kn sustained, "
974
                f"gusts {r(gust)} kn, {compass(an['dir'][pk])}")
975

976
    print("\nEvery storm at the base level only:")
977
    for a, b in mine:
978
        print(describe(a, b))
979
    if not mine:
980
        print("  none")
981
    for level in (30, 26):
982
        st = by_gust[level][1]
983
        print(f"\nEvery storm at gusts {level}+ kn ({len(st)}):")
984
        for a, b in st:
985
            print(describe(a, b))
986

987
    print("\nThe 20 windiest days in the period (model consensus), to compare with what you remember:")
988
    best = {}
989
    for i, t in enumerate(times):
990
        k = t.date()
991
        w, g = an["wind"][i], an["gust"][i]
992
        cur_w, cur_g, cur_i = best.get(k, (0, 0, i))
993
        if w is not None and w > cur_w:
994
            cur_w, cur_i = w, i
995
        if g is not None and g > cur_g:
996
            cur_g = g
997
        best[k] = (cur_w, cur_g, cur_i)
998
    for k, (w, g, i) in sorted(best.items(), key=lambda kv: -kv[1][1])[:20]:
999
        print(f"  {times[i]:%a %b %d %Y}  {r(w)} kn sustained, gusts {r(g)} kn, {compass(an['dir'][i])}")
1000
    if failed:
1001
        print("\nModels with no archive: " + ", ".join(n for n, _ in failed))
1002
    return 0
1003

1004

1005
# ============================================================================
1006
# State (the "briefing" key of state.json)
1007
# ============================================================================
1008
def read_bstate() -> dict:
1009
    try:
1010
        raw = json.loads(STATE_FILE.read_text())
1011
        b = raw.get("briefing")
1012
        return b if isinstance(b, dict) else {}
1013
    except Exception:
1014
        return {}
1015

1016

1017
def write_bstate(b: dict) -> None:
1018
    try:
1019
        raw = json.loads(STATE_FILE.read_text())
1020
        if not isinstance(raw, dict):
1021
            raw = {}
1022
    except Exception:
1023
        raw = {}
1024
    raw["briefing"] = b
1025
    tmp = STATE_FILE.with_suffix(".tmp")
1026
    tmp.write_text(json.dumps(raw, indent=2) + "\n")
1027
    os.replace(tmp, STATE_FILE)
1028

1029

1030
def current_slot(now: datetime, check_hours: list) -> Optional[str]:
1031
    past = [h for h in sorted(check_hours) if h <= now.hour]
1032
    return f"{now:%Y-%m-%d}-{past[-1]:02d}" if past else None
1033

1034

1035
def is_due(now: datetime, cfg: dict, b: dict) -> bool:
1036
    slot = current_slot(now, cfg["check_hours"])
1037
    return slot is not None and b.get("slot") != slot
1038

1039

1040
# ============================================================================
1041
# Entry points
1042
# ============================================================================
1043
def current_dock(raw_site: dict) -> Optional[dict]:
1044
    """The WFC dock Tempest's reading right now, or {"error": why}. None when
1045
    the site has no Tempest. Never raises: the briefing goes out regardless."""
1046
    src = next((s_ for s_ in raw_site.get("observation_sources", [])
1047
                if s_.get("type") == "tempest" and s_.get("enabled", True) is not False
1048
                and s_.get("station_id")), None)
1049
    if src is None:
1050
        return None
1051
    try:
1052
        import tempest
1053
        t = tempest.fetch_tempest(src["station_id"], auth=src.get("auth", "token"))
1054
        age = (time.time() - t["observed_epoch"]) / 60
1055
        if age > 30:
1056
            return {"error": f"last reading {age:.0f} min old"}
1057
        return {"wind_kn": t["wind_kn"], "gust_kn": t.get("gust_kn"), "dir": t.get("wind_dir_deg"),
1058
                "age_min": max(age, 0)}
1059
    except Exception as e:
1060
        return {"error": str(e)[:120] or type(e).__name__}
1061

1062

1063
def send(subject, text, html, png) -> Optional[bool]:
1064
    import monitor
1065
    to = (os.environ.get("BRIEFING_TO") or "").strip()
1066
    if to:
1067
        os.environ["EMAIL_TO"] = to
1068
    return monitor.send_email(subject, text, html, png)
1069

1070

1071
def clock(tz) -> datetime:
1072
    return datetime.now(tz)
1073

1074

1075
# ============================================================================
1076
# NWS alerts
1077
# ============================================================================
1078
def _alert_key(props: dict) -> str:
1079
    """One name for an alert through all its updates: office, phenomenon,
1080
    significance and event number from its VTEC code (KOKX.HW.W.0003).
1081
    Falls back to the event name and the hour it starts."""
1082
    import re
1083
    for v in ((props.get("parameters") or {}).get("VTEC") or []):
1084
        m = re.search(r"/\w\.\w{3}\.(\w{4})\.(\w{2})\.(\w)\.(\d{4})\.", str(v))
1085
        if m:
1086
            return ".".join(m.groups())
1087
    return f"{props.get('event')}|{str(props.get('onset') or props.get('effective') or '')[:13]}"
1088

1089

1090
def parse_alerts(features: list, cfg: dict, tz) -> list:
1091
    """NWS alert features -> [{event, key, trigger, show, rank, onset, ends}],
1092
    one per alert. trigger = starts a briefing; show = worth listing in the
1093
    email; rank = 1 for a watch, 2 for a warning. No network: tested offline."""
1094
    trig = {str(t).lower() for t in cfg.get("nws_triggers") or []}
1095
    words = [str(w).lower() for w in cfg.get("nws_show_words") or []]
1096
    out, seen = [], set()
1097
    for feat in features or []:
1098
        p = (feat or {}).get("properties") or {}
1099
        ev = p.get("event")
1100
        if not ev or str(p.get("status") or "Actual") != "Actual":      # skip NWS tests and exercises
1101
            continue
1102
        key = _alert_key(p)
1103
        if key in seen:
1104
            continue
1105
        seen.add(key)
1106

1107
        def when(*fields):
1108
            for f in fields:
1109
                try:
1110
                    return datetime.fromisoformat(p[f]).astimezone(tz)
1111
                except Exception:
1112
                    continue
1113
            return None
1114

1115
        low = ev.lower()
1116
        out.append({"event": ev, "key": key, "trigger": low in trig,
1117
                    "show": any(w in low for w in words),
1118
                    "rank": 2 if "warning" in low else 1,
1119
                    "onset": when("onset", "effective", "sent"), "ends": when("ends", "expires")})
1120
    return out
1121

1122

1123
def fetch_nws(raw_site: dict, cfg: dict) -> tuple:
1124
    """(alerts, complete): active NWS alerts for the dock and its marine
1125
    zone(s). complete is False when a query failed, so what is missing is
1126
    never read as 'no alerts'. Never raises."""
1127
    try:
1128
        import requests
1129
        tz = ZoneInfo(raw_site["timezone"])
1130
        loc = raw_site["location"]
1131
        queries = [{"point": f"{loc['lat']},{loc['lon']}"}]
1132
        queries += [{"zone": z} for z in raw_site.get("nws_marine_zones") or []]
1133
    except Exception as e:
1134
        print(f"briefing: NWS alerts not checked ({type(e).__name__}: {e})")
1135
        return [], False
1136
    feats, complete = [], True
1137
    for q in queries:
1138
        for attempt in (1, 2):
1139
            try:
1140
                resp = requests.get(NWS_ALERTS, params=q, timeout=12,
1141
                                    headers={"User-Agent": NWS_USER_AGENT, "Accept": "application/geo+json"})
1142
                if resp.status_code != 200:
1143
                    raise RuntimeError(f"HTTP {resp.status_code}")
1144
                feats += (resp.json() or {}).get("features") or []
1145
                break
1146
            except Exception as e:
1147
                if attempt == 2:
1148
                    complete = False
1149
                    print(f"briefing: NWS alerts query {q} failed ({type(e).__name__}: {e})"[:200])
1150
                else:
1151
                    time.sleep(2)
1152
    try:
1153
        return parse_alerts(feats, cfg, tz), complete
1154
    except Exception as e:                       # an odd payload must never stop the model check
1155
        print(f"briefing: NWS alerts unreadable ({type(e).__name__}: {e})"[:200])
1156
        return [], False
1157

1158

1159
def nws_lines(alerts: list, now: datetime) -> list:
1160
    """Bullets naming what NWS has out: trigger alerts with their times, then
1161
    the other wind and marine alerts by name."""
1162
    out = []
1163
    for a in sorted((a for a in alerts if a["trigger"]), key=lambda a: -a["rank"]):
1164
        if a["onset"] and a["onset"] > now:
1165
            span = f"from {fmt_when(a['onset'], now)}" + (f" to {fmt_when(a['ends'], now)}" if a["ends"] else "")
1166
        else:
1167
            span = "in effect now" + (f", until {fmt_when(a['ends'], now)}" if a["ends"] else "")
1168
        out.append(f"National Weather Service: {a['event']} {span}.")
1169
    other = sorted({a["event"] for a in alerts if a["show"] and not a["trigger"]})
1170
    if other:
1171
        out.append("Also out from the National Weather Service: " + ", ".join(other) + ".")
1172
    return out
1173

1174

1175
def nws_window_event(sig: Optional[dict], an: dict) -> Optional[dict]:
1176
    """The hours of the forecast that fall inside an NWS-only storm's window,
1177
    so the asset list can still be worked out for them."""
1178
    s, e = (_t(sig.get("start")), _t(sig.get("end"))) if sig else (None, None)
1179
    if s is None or e is None:
1180
        return None
1181
    idx = [i for i, t in enumerate(an["times"]) if s <= t < e]
1182
    return {"i0": idx[0], "i1": idx[-1]} if idx else None
1183

1184

1185
# ============================================================================
1186
# The decision: what, if anything, to send
1187
# ============================================================================
1188
def main(argv: list) -> int:
1189
    raw_site, cfg = load_config()
1190
    tz = ZoneInfo(raw_site["timezone"])
1191
    now = clock(tz)
1192
    tag = raw_site.get("short_name", "WFC")
1193
    mode = next((a for a in argv if a in ("--due", "--auto", "--preview", "--print", "--backtest")), "--print")
1194
    b = read_bstate()
1195

1196
    if mode == "--backtest":
1197
        return backtest(raw_site, cfg, now)
1198

1199
    slot_due = is_due(now, cfg, b)
1200
    if mode == "--due" and slot_due:
1201
        return 0
1202

1203
    # NWS: a trigger alert we have not dealt with yet makes a run due at any hour.
1204
    alerts, nws_complete = fetch_nws(raw_site, cfg)
1205
    trig = [a for a in alerts if a["trigger"]]
1206
    ack = [k for k in (b.get("nws_ack") or []) if isinstance(k, str)]
1207
    new_trig = [a for a in trig if a["key"] not in ack]
1208
    if mode == "--due":
1209
        return 0 if new_trig else 1
1210
    if mode == "--auto" and not slot_due and not new_trig:
1211
        print("briefing: not due")
1212
        return 0
1213
    if new_trig:
1214
        print("briefing: new NWS alert: " + ", ".join(a["event"] for a in new_trig))
1215

1216
    prev = b.get("sent") if isinstance(b.get("sent"), dict) else None
1217
    rank = max((a["rank"] for a in trig), default=0)
1218
    top_alert = max(trig, key=lambda a: a["rank"])["event"] if trig else None
1219
    slot = current_slot(now, cfg["check_hours"])
1220

1221
    def acknowledge():
1222
        """Every trigger alert on file is now dealt with; forget the ended ones."""
1223
        keep = [k for k in ack if not nws_complete or k in {a["key"] for a in trig}]
1224
        b["nws_ack"] = sorted(set(keep) | {a["key"] for a in trig})
1225
        b["nws_tries"] = 0
1226

1227
    times, models, failed = fetch_models(raw_site, cfg, now)
1228
    if len(models) < cfg["min_models"]:
1229
        print(f"briefing: only {len(models)} model(s) answered; cannot judge agreement")
1230
        if mode != "--auto":
1231
            return 1
1232
        if slot_due:
1233
            tries = b.get("tries", 0) + 1 if b.get("try_slot") == slot else 1
1234
            b.update(try_slot=slot, tries=tries)
1235
            if tries >= 3:
1236
                b["slot"] = slot                     # give up on this slot
1237
        if new_trig:
1238
            # An NWS alert must not wait on a model outage: after three failed
1239
            # runs, send what NWS says by itself.
1240
            b["nws_tries"] = int(b.get("nws_tries") or 0) + 1
1241
            sig = nws_signature(trig)
1242
            if b["nws_tries"] >= 3 and sig is not None:
1243
                lines = nws_lines(alerts, now)
1244
                head = f"NWS {top_alert} for the WFC area"
1245
                why = ("The forecast models could not be reached, so this briefing has no wind forecast "
1246
                       "or chart. Check the marine forecast.")
1247
                text = head + "\n\n" + "\n".join(f"  • {l}" for l in lines) + "\n\n" + why
1248
                html = (f'<div style="font-family:Arial,Helvetica,sans-serif;font-size:15px;color:#222;'
1249
                        f'line-height:1.5;max-width:640px"><p><b>{esc(head)}</b></p><ul>' +
1250
                        "".join(f"<li>{esc(l)}</li>" for l in lines) + f"</ul><p>{esc(why)}</p></div>")
1251
                if send(f"⚠️ {tag} storm briefing — NWS {top_alert}", text, html, None) is True:
1252
                    if same_storm(prev, sig):
1253
                        prev["nws_rank"] = max(rank, int(prev.get("nws_rank") or 0))
1254
                        b["sent"] = prev
1255
                    else:
1256
                        b["sent"] = dict(sig, updates=0, nws_rank=rank, cur_start=sig["start"],
1257
                                         daybefore=in_daybefore_window(_t(sig["start"]), now, cfg, 6))
1258
                    acknowledge()
1259
        write_bstate(b)
1260
        return 1
1261

1262
    an = analyze(times, models, cfg)
1263
    headline, bullets = build_bullets(an, cfg, now)
1264
    ev = an["main"]
1265
    sig = event_signature(ev) or nws_signature(trig)
1266
    cs = _t(sig["start"]) if sig else None
1267
    if ev is None and sig is not None:               # a storm known only from the NWS alert
1268
        headline = (f"NWS {top_alert} for the WFC area, {fmt_when(cs, now)} to "
1269
                    f"{fmt_when(_t(sig['end']), now)}. The models do not agree on storm-level wind at the dock yet")
1270
    cur = current_dock(raw_site)
1271
    lead = ([current_line(cur, an)] if cur else []) + nws_lines(alerts, now)
1272
    bullets = lead + bullets
1273
    span = ev or nws_window_event(sig, an)
1274
    assets = assets_to_secure(span, an, cfg) if span else []
1275
    notes = []
1276
    if failed:
1277
        notes.append("Models that did not answer this run: " + ", ".join(n for n, _ in failed) + ".")
1278
    if not nws_complete:
1279
        notes.append("National Weather Service alerts could not be fully checked this run.")
1280
    note = " ".join(notes)
1281
    print(headline)
1282
    for line in bullets:
1283
        print("  •", line)
1284
    for m in an["per_model"]:
1285
        print(f"  {m['name']:<6} peak {r(m['peak_kn'])} kn, gust {r(m['peak_gust_kn'])} kn, "
1286
              f"{m['hours_over']} h at briefing level")
1287
    if mode == "--print":
1288
        return 0
1289

1290
    if mode == "--preview":
1291
        png = render_png(an, cfg, now, headline, "PREVIEW", cur)
1292
        text, html = build_email("PREVIEW (manual test). " + headline, bullets, assets, an, cfg, now,
1293
                                 png is not None, note)
1294
        ok = send(f"🧪 {tag} storm briefing (preview) — {now:%a %-I:%M %p}", text, html, png)
1295
        return 0 if ok is True else 1
1296

1297
    # --auto
1298
    in_window = in_daybefore_window(cs, now, cfg)
1299
    # Any email sent this close to the start does the day-before briefing's job,
1300
    # so a second one is not sent a few hours later.
1301
    covers_daybefore = in_daybefore_window(cs, now, cfg, slack_hours=6)
1302
    if ev is not None:
1303
        what = f"{ev['level_name']}, {compass(ev['dir'])} wind from {fmt_when(ev['start'], now)}"
1304
        what += f", {gust_range(ev)}" if gust_range(ev) else ""
1305
    elif sig is not None:
1306
        what = f"NWS {top_alert} from {fmt_when(cs, now)}"
1307

1308
    def deliver(kind: str, reasons: list) -> bool:
1309
        word = {"new": "", "update": "UPDATE", "daybefore": "DAY BEFORE"}[kind]
1310
        body = list(bullets)
1311
        if reasons:
1312
            body.insert(0, "Why you are getting this: " + "; ".join(reasons) + ".")
1313
        png = render_png(an, cfg, now, headline, word, cur)
1314
        text, html = build_email(headline, body, assets, an, cfg, now, png is not None, note)
1315
        return send(f"⚠️ {tag} storm briefing — {word + ': ' if word else ''}{what}", text, html, png) is True
1316

1317
    if sig is not None and not same_storm(prev, sig):
1318
        # A storm we have not briefed: the first notice.
1319
        if not deliver("new", []):
1320
            print("briefing: email not sent; will retry on the next run")
1321
            return 1
1322
        b["sent"] = dict(sig, updates=0, nws_rank=rank, daybefore=covers_daybefore, cur_start=sig["start"])
1323
        write_bstate(b)
1324
    elif sig is not None:
1325
        # The storm already briefed. Email again only for a reason, and never once it has started.
1326
        arrived = cs is not None and now >= cs
1327
        reasons, kind, daybefore_now = [], "update", False
1328
        if not arrived:
1329
            reasons = update_reasons(prev, sig, cfg)
1330
            if rank > int(prev.get("nws_rank") or 0):
1331
                reasons.append(f"the National Weather Service has issued a {top_alert}")
1332
            daybefore_now = slot_due and in_window and not prev.get("daybefore")
1333
            if daybefore_now:
1334
                kind = "update" if reasons else "daybefore"
1335
                reasons.append("this is the day-before briefing, built on the newest model runs")
1336
        if reasons and (daybefore_now or int(prev.get("updates") or 0) < cfg["max_updates"]):
1337
            if not deliver(kind, reasons):
1338
                print("briefing: update not sent; will retry on the next run")
1339
                return 1
1340
            prev = dict(prev, start=sig["start"], end=max(prev.get("end", ""), sig["end"]),
1341
                        peak=max(int(prev.get("peak") or 0), sig["peak"]),
1342
                        gust=max(int(prev.get("gust") or 0), sig["gust"]),
1343
                        level=max(int(prev.get("level", 1)), sig["level"]),
1344
                        nws_rank=max(rank, int(prev.get("nws_rank") or 0)),
1345
                        updates=int(prev.get("updates") or 0) + 1,
1346
                        daybefore=bool(prev.get("daybefore")) or covers_daybefore, cur_start=sig["start"])
1347
        else:
1348
            # same storm, nothing new enough: stay quiet, but keep tracking its window
1349
            prev["end"] = max(prev.get("end", ""), sig["end"])
1350
            prev["cur_start"] = sig["start"]
1351
            print("briefing: this storm has already been briefed; nothing sent")
1352
        b["sent"] = prev
1353
        write_bstate(b)
1354
    elif prev is not None:
1355
        p_start, p_end = _t(prev.get("cur_start") or prev.get("start")), _t(prev.get("end"))
1356
        if p_start is not None and now < p_start:
1357
            # briefed, and it has dropped out of the forecast before arriving
1358
            png = render_png(an, cfg, now, headline, "STAND DOWN", cur)
1359
            text, html = build_email("Stand down: the storm briefed earlier is no longer expected. " + headline,
1360
                                     bullets, [], an, cfg, now, png is not None, note)
1361


            if send(f"✅ {tag} storm briefing — stand down, storm no longer expected",
1362
                    text, html, png) is not True:
1363
                return 1
1364
            b["sent"] = None
1365
        elif p_end is None or now > p_end + timedelta(hours=12):
1366
            b["sent"] = None                       # the storm has come and gone
1367
            print("briefing: earlier storm has passed; cleared")
1368
        else:
1369
            print("briefing: earlier storm under way or just ended; nothing sent")
1370
    else:
1371
        print("briefing: nothing agreed; no email")
1372
    acknowledge()
1373
    if slot_due:
1374
        b.update(slot=slot, try_slot=None, tries=0)
1375
    write_bstate(b)
1376
    return 0
1377

1378

1379
if __name__ == "__main__":
1380
    sys.exit(main(sys.argv[1:]))
1381
