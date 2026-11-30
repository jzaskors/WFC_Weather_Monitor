"""
status_card.py — draws the WFC status card: what every source reads and
where the monitor stands, as one picture.

Every monitor run prints one line to its log:

    STATUS_JSON {...}

That line is the whole picture at that moment: each station's reading (or why
it is missing), the weighted blend, the forecast models, lightning, NWS
alerts, the trend outlook, and the call on file for each activity. This
script turns it into a PNG.

    python status_card.py run.log  card.png      # finds the STATUS_JSON line in a log
    python status_card.py status.json card.png   # or reads the JSON directly

HOW TO GET A FRESH ONE
  * 7 AM to 8 PM the real monitor runs every 10 minutes, so the newest
    "WFC Weather Monitor" run log is at most 10 minutes old.
  * Any time, "Monitor dry run" does the same checks on live data without
    emailing anyone or changing anything, and prints the same line.

Needs matplotlib (not in requirements.txt; the monitor itself never draws this).
"""

from __future__ import annotations

import json
import sys
import textwrap
from datetime import datetime

INK, INK2, MUTED, RULE, PAPER, PANEL = "#1c2733", "#46586a", "#7b8a99", "#d9e0e6", "#ffffff", "#f4f7f9"
BAR, GUST, MODEL = "#2b6cb0", "#1c2733", "#8fa3b5"
RED, GREEN, AMBER = "#c62828", "#2b8a57", "#b87400"
MARK = "STATUS_JSON "


def load(path: str) -> dict:
    text = open(path, encoding="utf-8", errors="replace").read()
    if MARK in text:
        line = [ln for ln in text.splitlines() if MARK in ln][-1]
        return json.loads(line[line.index(MARK) + len(MARK):])
    return json.loads(text)


def kn(v) -> str:
    return "–" if v is None else f"{round(v)}"


def reading_text(wind, gust, compass, extra="") -> str:
    g = f" g{kn(gust)}" if gust is not None else ""
    return f"{kn(wind)}{g} kn {compass or ''}".strip() + (f"  ·  {extra}" if extra else "")


def activity_state(a: dict, need: int) -> tuple:
    """(word, color, detail) for one activity's standing."""
    held, now = a["on_file"] == "STOP", a["reads_now"]
    short = list(dict.fromkeys(r.split(" — ")[0] for r in a["reasons"]))    # forecast and measured can repeat
    if held and now == "STOP":
        return "HALT", RED, "; ".join(short[:3])
    if held and now == "CAUTION":
        return "HALT", RED, "Under the HALT line but not yet below the resume line. Holding."
    if held:
        return "HALT", RED, f"Below the resume line. Clearing: {a.get('below_runs', 0)} of {need} checks."
    if now == "STOP":
        return "CLEAR", AMBER, "On file as CLEAR, but this reading is over the HALT line."
    if now == "CAUTION":
        return "CLEAR", AMBER, "Nearing HALT: " + "; ".join(short[:2])
    return "CLEAR", GREEN, "All readings under the lines."


def render(snap: dict, out_path: str) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import FancyBboxPatch

    plt.rcParams["font.family"] = "DejaVu Sans"
    stations = snap.get("stations") or []
    obs, fc = snap.get("observation"), snap.get("forecast") or {}
    models = ((fc.get("agreement") or {}).get("winds") or {})
    mon = snap.get("monitor") or {}
    acts = mon.get("activities") or [{"label": a["label"], "id": a["id"], "reads_now": a["level"],
                                      "on_file": a["level"], "reasons": a["headline_reasons"]}
                                     for a in snap.get("activities", [])]
    limits = snap.get("limits") or {}

    # ---- rows of the chart: blend, each station, then each forecast model ----
    rows = []
    if obs:
        rows.append(dict(kind="blend", label="Weighted blend (what the monitor uses)", wind=obs["wind_kn"],
                         gust=obs["gust_kn"], text=reading_text(obs["wind_kn"], obs["gust_kn"], obs["dir_compass"])))
    for s in stations:
        tag = f"weight {s['weight']:g}"
        if s["ok"]:
            off = f", minus {s['exposure_offset_kn']:g} kn (exposed)" if s.get("exposure_offset_kn") else ""
            rows.append(dict(kind="station", label=s["label"], sub=tag + off, wind=s["wind_kn"], gust=s["gust_kn"],
                             text=reading_text(s["wind_kn"], s["gust_kn"], s["dir_compass"], f"{s['age_min']} min ago")))
        else:
            why = textwrap.shorten(s.get("why", ""), 34, placeholder="…")
            rows.append(dict(kind="down", label=s["label"], sub=f"{tag}  ·  {why}" if why else tag,
                             wind=None, gust=None, text="not reporting"))
    for name, w in models.items():
        is_primary = (fc.get("source") or "").startswith(name)
        rows.append(dict(kind="model", label=f"{name} forecast for right now", sub="primary model" if is_primary else "",
                         wind=w, gust=fc.get("gust_kn") if is_primary else None,
                         text=reading_text(w, fc.get("gust_kn") if is_primary else None,
                                           fc.get("dir_compass") if is_primary else "")))

    notes = []
    lt = snap.get("lightning")
    if lt and lt.get("sensor_offline"):
        notes.append(("Lightning", "sensor not reporting"))
    elif lt and lt.get("distance_mi") is not None:
        notes.append(("Lightning", f"{lt['distance_mi']} mi, {lt['minutes_ago']} min ago" + (" (HALT)" if lt.get("halt") else "")))
    else:
        notes.append(("Lightning", "none detected"))
    notes.append(("NWS alerts", ", ".join(snap.get("nws_alerts") or []) or "none"))
    rain = fc.get("precip_in_hr")
    vis = fc.get("vis_mi")
    notes.append(("Rain / visibility", f"{'–' if rain is None else f'{rain:.2f}'} in/hr  ·  {'–' if vis is None else f'{vis:g}'} mi"))
    for g in snap.get("data_gaps") or []:
        notes.append(("Data gap", g))
    outlook = snap.get("outlook") or []

    WRAP = 92
    note_lines = [(k, textwrap.wrap(v, WRAP - 16) or [""]) for k, v in notes]
    outlook_lines = [textwrap.wrap(o, WRAP) or [""] for o in outlook]
    n_text = sum(len(v) for _, v in note_lines) + sum(len(v) for v in outlook_lines) + (2 if outlook else 0)

    # ---- layout, in inches ----
    W = 10.0
    h_head, h_tiles, h_chart, h_text = 1.05, 1.75, 0.62 * len(rows) + 1.0, 0.27 * n_text + 0.55
    H = h_head + h_tiles + h_chart + h_text
    fig = plt.figure(figsize=(W, H), dpi=160, facecolor=PAPER)

    def band(top, height):
        ax = fig.add_axes([0.04, 1 - (top + height) / H, 0.92, height / H])
        ax.set_xlim(0, 1); ax.set_ylim(0, 1); ax.axis("off")
        return ax

    # ---- header ----
    ax = band(0, h_head)
    try:
        when = datetime.fromisoformat(snap["generated_at"]).strftime("%a %b %-d, %-I:%M %p")
    except Exception:
        when = snap.get("generated_at", "")
    site = (snap.get("site") or {})
    ax.text(0, 0.62, f"{site.get('short_name', 'WFC')} status  ·  {site.get('area_name', '')}", fontsize=19,
            fontweight="bold", color=INK, va="center")
    kind = "dry run on live data, nothing sent or changed" if mon.get("dry_run") else "from the live monitor run"
    hours = "" if snap.get("in_operating_hours", True) else "  ·  outside operating hours"
    ax.text(0, 0.2, f"{when}  ·  {kind}{hours}", fontsize=11, color=INK2, va="center")

    # ---- monitor state tiles ----
    ax = band(h_head, h_tiles)
    n = max(len(acts), 1)
    gap = 0.025
    tw = (1 - gap * (n - 1)) / n
    for i, a in enumerate(acts):
        x = i * (tw + gap)
        word, color, detail = activity_state(a, mon.get("clear_confirm_runs", 3))
        ax.add_patch(FancyBboxPatch((x, 0.06), tw, 0.9, boxstyle="round,pad=0,rounding_size=0.02",
                                    facecolor=PANEL, edgecolor=RULE, linewidth=1))
        ax.add_patch(FancyBboxPatch((x, 0.06), 0.012, 0.9, boxstyle="round,pad=0,rounding_size=0.006",
                                    facecolor=color, edgecolor="none"))
        ax.text(x + 0.03, 0.82, a["label"], fontsize=11.5, color=INK2, va="center")
        ax.text(x + 0.03, 0.59, word, fontsize=24, fontweight="bold", color=color, va="center")
        for j, ln in enumerate(textwrap.wrap(detail, 52)[:2]):
            ax.text(x + 0.03, 0.38 - j * 0.115, ln, fontsize=9.5, color=INK, va="center")
        lim = limits.get(a["id"])
        if lim:
            t = f"HALT at {lim['wind_halt']:g} kn or gusts {lim['gust_halt']:g}"
            if lim.get("offshore_halt") is not None:
                t += f", {lim['offshore_halt']:g} offshore"
            ax.text(x + 0.03, 0.135, t, fontsize=8.5, color=MUTED, va="center")

    # ---- chart of every source ----
    top = h_head + h_tiles
    ax = fig.add_axes([0.36, 1 - (top + h_chart - 0.55) / H, 0.40, (h_chart - 0.95) / H])
    vals = [v for r in rows for v in (r["wind"], r["gust"]) if v is not None]
    lim_vals = [v for lm in limits.values() for v in (lm["wind_halt"], lm["gust_halt"])]
    xmax = max(vals + lim_vals + [20]) * 1.08
    ax.set_xlim(0, xmax); ax.set_ylim(len(rows) - 0.5, -0.5)
    for sp in ("top", "right", "left"):
        ax.spines[sp].set_visible(False)
    ax.spines["bottom"].set_color(RULE)
    ax.tick_params(axis="x", colors=MUTED, labelsize=9, length=0)
    ax.set_yticks([])
    ax.set_xlabel("knots   (bar = sustained wind, dot = gust)", fontsize=9, color=MUTED)
    ax.xaxis.grid(True, color=RULE, linewidth=0.6); ax.set_axisbelow(True)
    styles = [("-", INK2), ("--", INK2)]
    for (aid, lm), (ls, c) in zip(limits.items(), styles):
        label = next((a["label"] for a in acts if a["id"] == aid), aid).split(" ")[0]
        ax.axvline(lm["wind_halt"], color=c, linewidth=1, linestyle=ls, zorder=1)
        ax.text(lm["wind_halt"], -0.62, f"{label} HALT {lm['wind_halt']:g}", fontsize=8, color=INK2,
                ha="center", va="bottom")
    lab = fig.add_axes([0.04, ax.get_position().y0, 0.31, ax.get_position().height]); lab.axis("off")
    val = fig.add_axes([0.77, ax.get_position().y0, 0.19, ax.get_position().height]); val.axis("off")
    for a2 in (lab, val):
        a2.set_xlim(0, 1); a2.set_ylim(len(rows) - 0.5, -0.5)
    for i, r in enumerate(rows):
        color = {"blend": BAR, "station": BAR, "model": MODEL, "down": RULE}[r["kind"]]
        height = 0.56 if r["kind"] == "blend" else 0.36
        if r["wind"] is not None:
            ax.barh(i, r["wind"], height=height, color=color, zorder=3,
                    alpha=1.0 if r["kind"] != "station" else 0.78)
        if r["gust"] is not None:
            ax.plot([r["wind"] or 0, r["gust"]], [i, i], color=GUST, linewidth=1.2, zorder=4)
            ax.plot(r["gust"], i, "o", color=GUST, markersize=6.5, zorder=5,
                    markeredgecolor=PAPER, markeredgewidth=1.2)
        bold = r["kind"] == "blend"
        dim = r["kind"] == "down"
        lab.text(1, i - (0.13 if r.get("sub") else 0), textwrap.shorten(r["label"], 40, placeholder="…"), fontsize=10,
                 fontweight="bold" if bold else "normal", color=MUTED if dim else INK, ha="right", va="center")
        if r.get("sub"):
            lab.text(1, i + 0.2, r["sub"], fontsize=8, color=MUTED, ha="right", va="center")
        val.text(0.04, i, r["text"], fontsize=9.5 if not dim else 8.5, fontweight="bold" if bold else "normal",
                 color=MUTED if dim else INK, va="center")
    if any(r["kind"] == "model" for r in rows):
        first = next(i for i, r in enumerate(rows) if r["kind"] == "model")
        ax.axhline(first - 0.5, color=RULE, linewidth=1)

    # ---- notes and outlook ----
    ax = band(top + h_chart, h_text)
    step = 0.27 / h_text
    y = 1 - 0.3 / h_text
    ax.plot([0, 1], [y + step * 0.9, y + step * 0.9], color=RULE, linewidth=1)
    for k, lines in note_lines:
        ax.text(0, y, k, fontsize=10, fontweight="bold", color=AMBER if k == "Data gap" else INK2, va="center")
        for ln in lines:
            ax.text(0.17, y, ln, fontsize=10, color=INK, va="center")
            y -= step
    if outlook:
        y -= step * 0.5
        ax.text(0, y, "Outlook, next few hours", fontsize=10.5, fontweight="bold", color=INK2, va="center")
        y -= step * 1.1
        for lines in outlook_lines:
            for j, ln in enumerate(lines):
                ax.text(0.012 if j == 0 else 0.03, y, ("• " if j == 0 else "") + ln, fontsize=10, color=INK, va="center")
                y -= step
    fig.savefig(out_path, facecolor=PAPER)
    plt.close(fig)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print("usage: python status_card.py <run.log | status.json> <out.png>")
        raise SystemExit(2)
    render(load(sys.argv[1]), sys.argv[2])
    print(f"wrote {sys.argv[2]}")
