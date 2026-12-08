"""compare_paths.py — which ears heard it first, and did either miss?

Reads the bridge's gateway_trial/path_compare.jsonl (one line per arrival
from BOTH ingestion paths, written by bridge.py) and answers the trial's
questions:

  * per-message latency: gateway arrival vs extension arrival, and each
    against Discord's own posted timestamp — median / p95 / p99
  * one-sided messages: seen by the gateway only, or the extension only
    (by message id, creates only — edits are counted separately)
  * edit/delete coverage per path
  * failover windows: stretches where the gateway produced no arrivals
    while the extension kept trading (plus the reader's own
    gateway_events.jsonl disconnect record when provided)
  * per-channel breakdown

CLOCK ASSUMPTION (stated, not hidden): both paths run on the same PC
during the trial and both arrival stamps are taken by the bridge on that
PC's clock, so deltas are comparable. Discord's posted timestamp comes
from Discord's servers; a small constant offset between the two clocks
shifts both paths' "vs Discord" numbers equally and cancels out of the
gateway-minus-extension delta, which is the number the decision uses.

    python gateway_trial/compare_paths.py \
        [--compare gateway_trial/path_compare.jsonl] \
        [--events gateway_trial/gateway_events.jsonl] \
        [--out report.md] [--json report.json]

Pure functions + a thin CLI, so the math is testable offline.
"""

import argparse
import json
import os
import sys
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_COMPARE = os.path.join(HERE, "path_compare.jsonl")
DEFAULT_EVENTS = os.path.join(HERE, "gateway_events.jsonl")


def load_jsonl(path):
    rows = []
    if not path or not os.path.exists(path):
        return rows
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows


def percentile(values, q):
    """Nearest-rank percentile; None on empty. q in [0,100]."""
    if not values:
        return None
    xs = sorted(values)
    rank = max(1, int(round(q / 100.0 * len(xs))))
    return xs[min(rank, len(xs)) - 1]


def stats(values):
    if not values:
        return {"n": 0, "median": None, "p95": None, "p99": None,
                "mean": None, "min": None, "max": None}
    return {"n": len(values),
            "median": percentile(values, 50),
            "p95": percentile(values, 95),
            "p99": percentile(values, 99),
            "mean": sum(values) / len(values),
            "min": min(values), "max": max(values)}


def _first_arrivals(rows, path):
    """mid -> earliest arrival row for one path (creates only)."""
    out = {}
    for r in rows:
        if r.get("path") != path or r.get("event") not in (None, "create"):
            continue
        mid = str(r.get("mid") or "")
        if not mid or r.get("arrived_at") is None:
            continue
        if mid not in out or r["arrived_at"] < out[mid]["arrived_at"]:
            out[mid] = r
    return out


def _event_counts(rows, path, event):
    return {str(r.get("mid") or "") for r in rows
            if r.get("path") == path and r.get("event") == event
            and r.get("mid")}


def failover_windows(rows, gap_s=120.0):
    """Stretches where the extension kept arriving but the gateway was
    silent for longer than gap_s. A window opens at the last gateway
    arrival before the silence and closes at the next one (or at the
    last extension arrival if the gateway never came back)."""
    gw = sorted(r["arrived_at"] for r in rows
                if r.get("path") == "gateway" and r.get("arrived_at"))
    ext = sorted(r["arrived_at"] for r in rows
                 if r.get("path") == "extension" and r.get("arrived_at"))
    if not gw or not ext:
        return []
    windows = []
    bounds = [None] + gw + [None]
    for i in range(len(bounds) - 1):
        start, end = bounds[i], bounds[i + 1]
        lo = start if start is not None else ext[0]
        hi = end if end is not None else ext[-1]
        if hi - lo <= gap_s:
            continue
        during = [t for t in ext if lo < t < hi]
        if during:
            windows.append({"start": lo, "end": hi,
                            "seconds": round(hi - lo, 1),
                            "extension_arrivals": len(during)})
    return windows


def downtime_from_events(events):
    """Reader-side disconnect record → (count, total_seconds, longest).
    Pairs each disconnect with the next ready/resumed/connect event."""
    downs = []
    open_at = None
    for e in sorted(events, key=lambda x: x.get("wall") or 0):
        kind = e.get("event")
        wall = e.get("wall")
        if wall is None:
            continue
        if kind == "disconnect" and open_at is None:
            open_at = wall
        elif kind in ("ready", "resumed") and open_at is not None:
            downs.append(wall - open_at)
            open_at = None
    if open_at is not None and events:
        last = max((e.get("wall") or open_at) for e in events)
        downs.append(last - open_at)
    if not downs:
        return {"disconnects": 0, "total_s": 0.0, "longest_s": 0.0}
    return {"disconnects": len(downs),
            "total_s": round(sum(downs), 1),
            "longest_s": round(max(downs), 1)}


def compute_report(rows, events=None):
    gw = _first_arrivals(rows, "gateway")
    ext = _first_arrivals(rows, "extension")
    both = sorted(set(gw) & set(ext))
    gw_only = sorted(set(gw) - set(ext))
    ext_only = sorted(set(ext) - set(gw))

    delta, gw_vs_discord, ext_vs_discord = [], [], []
    per_channel = defaultdict(lambda: {"both": 0, "gw_only": 0,
                                       "ext_only": 0, "deltas": []})
    for mid in both:
        g, e = gw[mid], ext[mid]
        d = (g["arrived_at"] - e["arrived_at"]) * 1000.0
        delta.append(d)
        ch = str(g.get("channel_id") or e.get("channel_id") or "")
        per_channel[ch]["both"] += 1
        per_channel[ch]["deltas"].append(d)
        if g.get("discord_ts"):
            gw_vs_discord.append(
                (g["arrived_at"] - g["discord_ts"]) * 1000.0)
        if e.get("discord_ts"):
            ext_vs_discord.append(
                (e["arrived_at"] - e["discord_ts"]) * 1000.0)
    for mid in gw_only:
        per_channel[str(gw[mid].get("channel_id") or "")]["gw_only"] += 1
    for mid in ext_only:
        per_channel[str(ext[mid].get("channel_id") or "")]["ext_only"] += 1

    gw_updates = _event_counts(rows, "gateway", "update")
    ext_updates = _event_counts(rows, "extension", "update")
    gw_deletes = _event_counts(rows, "gateway", "delete")

    outcomes = defaultdict(int)
    for r in rows:
        outcomes[(r.get("path"), r.get("outcome"))] += 1

    channels = {}
    for ch, c in sorted(per_channel.items()):
        channels[ch] = {"both": c["both"], "gateway_only": c["gw_only"],
                        "extension_only": c["ext_only"],
                        "delta_ms": stats(c["deltas"])}

    return {
        "messages": {"both": len(both), "gateway_only": len(gw_only),
                     "extension_only": len(ext_only),
                     "gateway_only_sample": gw_only[:20],
                     "extension_only_sample": ext_only[:20]},
        "latency_ms": {
            "gateway_minus_extension": stats(delta),
            "gateway_vs_discord": stats(gw_vs_discord),
            "extension_vs_discord": stats(ext_vs_discord)},
        "edits": {"gateway_updates": len(gw_updates),
                  "extension_updates": len(ext_updates),
                  "both_saw_update": len(gw_updates & ext_updates),
                  "gateway_deletes": len(gw_deletes)},
        "failover_windows": failover_windows(rows),
        "downtime": downtime_from_events(events or []),
        "outcomes": {"%s/%s" % k: v for k, v in sorted(outcomes.items())},
        "channels": channels,
    }


def _fmt_stats(s):
    if not s or s["n"] == 0:
        return "no matched messages"
    return ("n=%d median %.0fms p95 %.0fms p99 %.0fms mean %.0fms "
            "(min %.0f, max %.0f)"
            % (s["n"], s["median"], s["p95"], s["p99"], s["mean"],
               s["min"], s["max"]))


def render_markdown(rep):
    m = rep["messages"]
    lines = [
        "# Gateway vs extension — path comparison",
        "",
        "Both arrival stamps are taken by the bridge on the trial PC's "
        "clock; Discord's posted time is Discord's clock. The "
        "gateway-minus-extension delta cancels any constant clock offset.",
        "",
        "## Messages (creates, by message id)",
        "",
        "- heard by both: **%d**" % m["both"],
        "- gateway only: **%d**" % m["gateway_only"],
        "- extension only: **%d**" % m["extension_only"],
        "",
        "## Latency",
        "",
        "- gateway − extension (negative = gateway faster): %s"
        % _fmt_stats(rep["latency_ms"]["gateway_minus_extension"]),
        "- gateway vs Discord posted: %s"
        % _fmt_stats(rep["latency_ms"]["gateway_vs_discord"]),
        "- extension vs Discord posted: %s"
        % _fmt_stats(rep["latency_ms"]["extension_vs_discord"]),
        "",
        "## Edits & deletes",
        "",
        "- gateway updates: %d · extension updates: %d · both saw: %d"
        % (rep["edits"]["gateway_updates"],
           rep["edits"]["extension_updates"],
           rep["edits"]["both_saw_update"]),
        "- gateway deletes recorded: %d" % rep["edits"]["gateway_deletes"],
        "",
        "## Failover",
        "",
    ]
    d = rep["downtime"]
    lines.append("- reader disconnects: %d · total downtime %.0fs · "
                 "longest %.0fs" % (d["disconnects"], d["total_s"],
                                    d["longest_s"]))
    if rep["failover_windows"]:
        for w in rep["failover_windows"]:
            lines.append("- gateway silent %.0fs with %d extension "
                         "arrivals inside it" % (w["seconds"],
                                                 w["extension_arrivals"]))
    else:
        lines.append("- no failover windows (gateway never silent >120s "
                     "while the extension traded)")
    lines += ["", "## Outcomes", ""]
    for k, v in rep["outcomes"].items():
        lines.append("- %s: %d" % (k, v))
    lines += ["", "## Per channel", "",
              "| channel | both | gw only | ext only | median delta |",
              "|---|---|---|---|---|"]
    for ch, c in rep["channels"].items():
        med = c["delta_ms"]["median"]
        lines.append("| %s | %d | %d | %d | %s |"
                     % (ch or "(unknown)", c["both"], c["gateway_only"],
                        c["extension_only"],
                        ("%.0fms" % med) if med is not None else "—"))
    lines.append("")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--compare", default=DEFAULT_COMPARE)
    ap.add_argument("--events", default=DEFAULT_EVENTS)
    ap.add_argument("--out", default=None)
    ap.add_argument("--json", default=None)
    args = ap.parse_args(argv)
    rows = load_jsonl(args.compare)
    if not rows:
        print("no comparison rows at %s — the bridge writes this file "
              "once the gateway trial runs" % args.compare)
        return 1
    rep = compute_report(rows, load_jsonl(args.events))
    md = render_markdown(rep)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(md)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(rep, f, indent=2)
    print(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
