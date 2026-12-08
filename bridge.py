"""
bridge.py — the only thing on your PC that is allowed to spend money.

The extension in your browser reads the room and decides "this is an order".
It then posts a plain description of that order here, and this file is what
talks to the broker.

The split is deliberate. Anything that can read your extension folder can read
everything inside it, and a browser extension folder is not a safe place for
account keys. So the browser holds no credentials at all — worst case, someone
who got into it can make this program place a one-contract order on a symbol
you allow-listed, during market hours, up to your daily cap. That is a bad
afternoon, not a drained account.

Menu number 5 starts it, hidden, and leaves it running. It listens on
127.0.0.1 only, which means nothing outside this machine can reach it — not your router, not
your wifi, not the internet.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import zlib
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# A Windows console (or the .bat's piped stdout) defaults to cp1252, and a
# caller name with an emoji in it — 👑KingBeeAri🐝, 8/25 — crashed entry_sent
# MID-ORDER on a bare print: the trade was PLACED at Webull and then never
# registered in the book, which is the worst possible order of events (the
# UBER triple). The stream itself is made unable to die on a character here,
# before anything else loads; note() below is belt-and-suspenders on top.
for _s in (sys.stdout, sys.stderr):
    try:
        if _s is not None and hasattr(_s, "reconfigure"):
            _s.reconfigure(errors="replace")
    except Exception:                                   # noqa: BLE001
        pass

# The book of what actually filled. Since entries sit on the bid, "an order went
# out" and "you own it" are two different events, and only this file knows which
# one has happened. Everything that closes a position asks it first.
import positions
import entry_slack
import index_mirror
import ratchet_tiers as _rt
import pullback as _pullback
import alert_revision
from request_journal import RequestJournal
from urllib.parse import urlparse, parse_qs

# Not `from zoneinfo import ZoneInfo` directly: Windows ships no timezone
# database, so that line takes the whole bridge down on a fresh PC. eastern.py
# uses the real one when it's there and falls back to the rule when it isn't.
from eastern import ET

HERE = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(HERE, "trades.log")
DAYS = os.path.join(HERE, "days")
PORT = 8787

# note() lives here, above its first call at import time.

# LINES THAT REPEAT AT EVERY BOOT AND MEAN NOTHING IN THE RECORD (9/4).
# trades.log is the permanent dated record — every audit tool reads it, the
# journal trues up from it, and it is the ONE thing that survives a git
# reset. It currently carries ~1,300 lines of startup banner from ~200
# restarts: 244 "test account: unlimited", 239 "Webull LIVE connected",
# 226 "paper quotes now come from the LIVE feed", 199 "TOPSTEP key VERIFIED".
# None of that is an event; it is the same sentence printed again.
#
# They still print to the CONSOLE, where they are genuinely useful — you want
# to see the boot state in the window. They just stop being written to the
# permanent record. Anything that actually HAPPENED is untouched.
_BOOT_NOISE = (
    "test account: unlimited",
    "paper quotes now come from the LIVE data feed",
    "key VERIFIED — connected for",
    "STRATEGY forced ON at bridge start",
    "AI READ  key verified",
    "QUOTE BUS on —",
    "STREAM on —",
    "Webull PAPER connected",
    "Webull LIVE connected",
)


# S12 (12/6 latency audit): append handles kept open, line-buffered.
# note() and _log_reader_usage() used to open+close their file on every
# call — ~0.04ms/line here, more under Windows AV scanning each open.
# Same lines, same order; rotation happens at boot (the .bat roll)
# before these handles exist. A failed write drops the handle and the
# next call reopens — logging must never touch the trading path.
_APPEND_FH = {}
_APPEND_LOCK = threading.Lock()


def _append_line(path, line):
    with _APPEND_LOCK:
        fh = _APPEND_FH.get(path)
        try:
            if fh is None:
                fh = open(path, "a", encoding="utf-8", buffering=1)
                _APPEND_FH[path] = fh
            fh.write(line)
            return
        except OSError:
            _APPEND_FH.pop(path, None)
            try:
                if fh is not None:
                    fh.close()
            except Exception:                           # noqa: BLE001
                pass
        # One plain retry on a fresh handle; still best-effort.
        try:
            with open(path, "a", encoding="utf-8") as fh2:
                fh2.write(line)
        except OSError:
            pass


def _log_reader_usage(read, lane, ok):
    """One JSONL line per AI read: provider, model, tokens, estimated $.

    Sep-28 ask ("AI reader cost unknown"): the live lane used to throw
    _usage away, so monthly spend was unanswerable from any log. Append-only
    and best-effort — a logging failure must never touch the read path."""
    try:
        if not isinstance(read, dict) or not read.get("_provider"):
            return
        usage = read.get("_usage_norm") or {}
        row = {"ts": time.time(), "lane": lane, "ok": bool(ok),
               "provider": read.get("_provider"), "model": read.get("_model"),
               "input_tokens": usage.get("input_tokens"),
               "output_tokens": usage.get("output_tokens"),
               "cost_usd": read.get("_cost_usd")}
        _append_line(os.path.join(HERE, "reader_usage.jsonl"),
                     json.dumps(row) + "\n")
    except Exception:                                   # noqa: BLE001
        pass


def note(line):
    stamp = datetime.now(ET).strftime("%H:%M:%S")
    try:
        print("%s  %s" % (stamp, line), flush=True)
    except Exception:                                   # noqa: BLE001
        # A console that can't take a character must never kill the caller —
        # that's how the 8/25 UBER entries went unrecorded. The UTF-8 file
        # write below is the record that matters; try an ASCII-safe echo and
        # move on regardless.
        try:
            print(("%s  %s" % (stamp, line)).encode("ascii", "replace")
                  .decode("ascii"), flush=True)
        except Exception:                               # noqa: BLE001
            pass
    # Boot banner: console yes, permanent record no. See _BOOT_NOISE.
    try:
        _l = str(line)
        if any(n in _l for n in _BOOT_NOISE):
            return
    except Exception:                                   # noqa: BLE001
        pass
    _append_line(LOG, "%s\t%s\n"
                 % (datetime.now(ET).isoformat(timespec="seconds"), line))


def open_discord_source_in_chrome(guild_id, channel_id, message_id):
    """Open one configured Discord source post in G's Discord Chrome profile.

    This accepts only a configured channel with matching Discord snowflakes.
    It is an evidence-viewing helper, never a Discord API or order path.
    """
    if not all(re.fullmatch(r"\d{17,20}", str(v or ""))
               for v in (guild_id, channel_id, message_id)):
        return False, "invalid Discord source"
    wanted = "https://discord.com/channels/%s/%s" % (guild_id, channel_id)
    try:
        with open(os.path.join(HERE, "extension", "rooms.txt"), encoding="utf-8") as fh:
            if not any(line.split("|", 2)[1].strip() == wanted
                       for line in fh if "|" in line and not line.lstrip().startswith("#")):
                return False, "channel is not configured"
    except OSError:
        return False, "room list unavailable"
    chrome = os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"),
                          "Google", "Chrome", "Application", "chrome.exe")
    if not os.path.exists(chrome):
        return False, "Chrome was not found"
    url = wanted + "/" + message_id
    try:
        # Profile 2 is the user-confirmed Discord profile. This opens a tab in
        # its existing window when available; it does not close/restart it.
        subprocess.Popen([chrome, "--profile-directory=Profile 2", url], close_fds=True)
        note("SOURCE  opened Discord evidence in Chrome: %s/%s" %
             (channel_id, message_id))
        return True, "opened in Chrome"
    except OSError:
        return False, "Chrome could not be started"

# Second opinion on size. The extension already caps this, but the extension
# is the part that lives in a browser, so it does not get the last word.
# Test mode runs the room's full pattern — 5 in, 5 more on an add — so its
# ceiling is higher than live's, where 2 is still the most a browser message
# is allowed to buy with real money.
HARD_MAX_QTY = 2
HARD_MAX_QTY_DRY = 10
# Exits get their own, higher ceiling. Average in twice and you hold three
# contracts; "all out" has to mean all three. Capping a sell at the buy limit
# would leave you still holding the rest and not know it.
HARD_MAX_SELL_QTY = 20

# The test-mode sizing pattern, which is his, not the room's: every entry is
# taken as 5 contracts, every add as 5 more, every trim sells ONE, and "all
# out" sells whatever is left. Trims moved from 3 to 1 on his word ("maybe in
# every trim we can sell 1 contract instead of 3") after day one showed the
# 3-lot ladder selling out before the room's big runners — the last SPY went
# at +30% while Brett rode to +65%. One per trim keeps runners on.
DRY_ENTRY_QTY = 5
DRY_ADD_QTY = 5
DRY_TRIM_QTY = 1

# Futures sizing runs smaller on purpose: one NQ point is $20 and Felony's
# trades swing hundreds of points, so 3 contracts trimmed one at a time
# mirrors his trim / 2nd trim / runner pattern without pretending a $4k
# account trades 5 NQ.
DRY_FUT_QTY = 3
# Equity test size, in DOLLARS: qty = round($1000 / share price). "we arnt
# working with real money anyways so might aswell start testing it out."
DRY_EQ_USD = 1000.0
DRY_FUT_TRIM_QTY = 1

# What one point of price movement is worth, per contract. THIS is the number
# that makes futures money real: get it wrong and the whole day is off by 5x.
FUT_MULT = {"NQ": 20.0, "MNQ": 2.0, "NNQ": 0.2, "ES": 50.0, "MES": 5.0,
            "NES": 0.5, "YM": 5.0, "MYM": 0.5, "RTY": 50.0, "M2K": 5.0,
            "CL": 1000.0, "MCL": 100.0, "GC": 100.0, "MGC": 10.0,
            "SI": 5000.0, "SIL": 1000.0, "NG": 10000.0}

def _wf_proof_by_symbol():
    """{micro: {ready, reason}} — the futures entry gate, per micro, for /mode
    and the popup. Every sentence here is the one execute() refuses with."""
    try:
        import webull_futures
        return {s: dict(zip(("ready", "reason"),
                            webull_futures.protection_proof_state(s)))
                for s in sorted(webull_futures.FUT_TRADED)}
    except Exception:                                   # noqa: BLE001
        return {}


def _wf_proof():
    """(both micros proven, one sentence) — what the popup shows when it has
    room for one line. The wording lives in webull_futures so the popup can
    never say something the refusal does not."""
    try:
        import webull_futures
        return webull_futures.protection_proof_summary()
    except Exception as e:                              # noqa: BLE001
        return False, "the futures proof could not be read (%s)" % str(e)[:80]


# The contract this bridge actually trades when a room calls a bigger root
# ("when felony mentions NQ and ES, we shoot the diminutive"). Index calls
# go to the NANOS (Gian, 2026-12-07: NES/NNQ, one tenth the micro). Same
# table the extension uses; kept here so an exit can find the position the
# entry made.
FUT_MICRO_OF = {"NQ": "NNQ", "MNQ": "NNQ", "ES": "NES", "MES": "NES",
                "YM": "MYM", "RTY": "M2K", "GC": "MGC", "CL": "MCL",
                "SI": "SIL"}


# ---- honest fill + his two tactics -----------------------------------------
# All OFF by default: nothing here changes a single number until he turns it
# on, so the scoreboard he's already reading stays comparable. These are the
# knobs behind "make the test tell the truth" and his two ideas.
def _sim():
    return CFG.get("simulation", {}) if isinstance(CFG, dict) else {}


def realism_on():
    # honest fills: cross the spread, pay fees. The default once he flips it.
    return bool(_sim().get("realistic_fills", False))


def fee_per(kind):
    s = _sim()
    if kind == "future":
        return float(s.get("fee_per_future", 1.24))   # ~ Webull futures/side
    if kind == "equity":
        return float(s.get("fee_per_share_lot", 0.0))
    return float(s.get("fee_per_contract", 0.65))      # ~ options exchange/OCC


def ladder_cfg():
    """His trim ladder from settings. Default is his stated plan: +10% same
    stop, +20% breakeven, +30% lock +10%, keep 2 runners."""
    s = _sim().get("auto_ladder", {})
    on = bool(s.get("enabled", False))
    keep = int(s.get("keep_runners", 2))
    rungs = s.get("rungs") or [
        {"at": 10.0, "sell": 1, "stop_to": None},
        {"at": 20.0, "sell": 1, "stop_to": 0.0},
        {"at": 30.0, "sell": 1, "stop_to": 10.0},
    ]
    return on, keep, rungs


def auto_be_cfg():
    """His secure-the-trade idea: after +N%, sell a slice and move the stop to
    breakeven so the rest can't lose. {enabled, at_pct, sell_frac}."""
    s = _sim().get("auto_breakeven", {})
    return (bool(s.get("enabled", False)),
            float(s.get("at_pct", 10.0)),
            float(s.get("sell_fraction", 0.10)))


def paper_on():
    """Webull PAPER trading (launched July 2026): route orders to Webull's
    simulated account for HONEST fills instead of our own model. It's the
    gold-standard test — real engine, real prices — while the per-room book
    still tags every fill to its channel. One flag in settings; needs WB
    connected to the paper endpoint. Falls back to the in-house sim if paper
    isn't reachable, which is exactly why that sim stays."""
    w = (CFG.get("execution", {}) or {}).get("webull", {}) or {}
    # Paper is the DEFAULT test engine now: once a sandbox key is saved it's on
    # automatically, no toggle needed. paper_trading can still be set false by
    # hand to force the in-house sim. Only actually "on" when the sandbox client
    # connected — otherwise the in-house sim carries it.
    # 8/12, his call: "don't execute trades in paper, but keep paper for
    # testing." So having sandbox keys is no longer enough to route real room
    # calls there — paper_trading must be switched ON deliberately. The client
    # still connects and the whole paper path stays intact, one flag away, for
    # a supervised test. Untouched keys + no flag = test rooms use the in-house
    # sim and the sandbox never sees an order it wasn't asked for.
    return bool(w.get("paper_trading", False)) and WB_PAPER is not None


def futures_on():
    """Always True — the old execution.futures_enabled switch is retired
    ("i dont want extra switches,, everything should be either testing
    or live"). Futures follow their room's LIVE/TESTING toggle like
    everything else; his CME data is confirmed live. The real gate on
    a Webull futures OPEN is the per-symbol protection proof in
    webull_futures.protection_proof_state, not this function. Kept as
    the one named door the futures branch asks, so a future kill
    switch has exactly one place to live."""
    return True


def build_stamp():
    """A short fingerprint of the extension folder.

    Chrome can't notice on its own that you changed a file — an unpacked
    extension is only re-read when something tells it to. So this program, which
    is already sitting on the same disk, watches the folder instead and hands the
    extension a fingerprint. When the fingerprint changes, the extension knows
    its own files are stale and reloads itself.

    Name, size and last-modified time is enough. Reading every file to hash it
    would be slower for no practical gain — nothing edits these files except you.
    """
    ext = os.path.join(HERE, "extension")
    bits = []
    try:
        for name in sorted(os.listdir(ext)):
            if name.startswith("."):
                continue
            # rooms.txt is DATA, not code (9/9): the popup's room switch
            # rewrites it through POST /rooms and the extension re-reads it
            # on its own (pollRoomsFile) — a flip must never reload the
            # extension mid-session.
            if name == "rooms.txt":
                continue
            p = os.path.join(ext, name)
            if not os.path.isfile(p):
                continue
            s = os.stat(p)
            bits.append("%s:%d:%d" % (name, s.st_size, int(s.st_mtime)))
    except OSError:
        # No extension folder next to this file — the bridge can be run from
        # anywhere. Say so plainly instead of pretending nothing ever changes.
        return ""
    return "%08x" % (zlib.crc32("|".join(bits).encode("utf-8")) & 0xFFFFFFFF)


ROOMS_TXT = os.path.join(HERE, "extension", "rooms.txt")
ROOM_STATES = ("on", "off", "lapsed")


# Every flag apply_room_rules() reads — the popup sends a room's WHOLE list
# back when one pill is clicked, so a flag missing here freezes that room's
# pills (Chika: pivot=NQ,readonly,always could not drop "always", 9/17).
ROOM_RULE_FLAGS = ("bare", "always", "readonly", "dotdate")   # + sym=XXX, pivot=XXX


def read_rooms():
    """extension/rooms.txt → [{id, url, label, group, state, rules, why}],
    file order, every room (on / off / lapsed). A line with no 5th field is
    `on` — what every line meant before the state column existed (9/9).
    6th field (9/9 evening, "room rules on the room line"): comma flags —
      bare      an entry with no verb still counts ("SPY 650c 1.20")
      sym=SPX   the symbol to assume when the call names none
      always    tab stays open 24h (futures rooms); everything else opens
                9:15 and closes 4:30 PM ET (extension ROOM_HOURS)
    The bridge derives dot_date_channels / entry_no_verb_channels /
    default_symbol_channels from these — settings.json no longer holds them."""
    rooms, last_comment = [], ""
    with open(ROOMS_TXT, encoding="utf-8") as f:
        for ln in f:
            t = ln.strip()
            if not t:
                last_comment = ""
                continue
            if t.startswith("#"):
                last_comment = t.lstrip("#").strip()
                continue
            p = [x.strip() for x in t.split("|")]
            if len(p) < 4 or not p[0]:
                continue
            state = (p[4] if len(p) > 4 and p[4] else "on").lower()
            rules = [x.strip().lower() for x in (p[5] if len(p) > 5 else "").split(",") if x.strip()]
            rooms.append({"id": p[0], "url": p[1], "label": p[2], "group": p[3],
                          "state": state, "rules": rules,
                          "why": "" if state == "on" else last_comment})
            last_comment = ""
    return rooms


def _rewrite_room_line(room_id, edit):
    """Find ONE room's line in rooms.txt and replace it with edit(fields) —
    the line keeps its spot and the comment above it. Atomic write."""
    room_id = str(room_id or "").strip()
    if not room_id:
        return False, "no room id"
    try:
        with open(ROOMS_TXT, encoding="utf-8") as f:
            lines = f.read().split("\n")
    except OSError as e:
        return False, "couldn't read rooms.txt: %s" % e
    hit = False
    for i, ln in enumerate(lines):
        t = ln.strip()
        if not t or t.startswith("#"):
            continue
        p = [x.strip() for x in t.split("|")]
        if len(p) < 4 or p[0] != room_id:
            continue
        while len(p) < 6:
            p.append("on" if len(p) == 4 else "")
        p = edit(p)
        lines[i] = "|".join(p).rstrip("|") if not p[5] else "|".join(p)
        hit = True
        break
    if not hit:
        return False, "room %s isn't a line in rooms.txt" % room_id
    tmp = ROOMS_TXT + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(lines))
        os.replace(tmp, ROOMS_TXT)
    except OSError as e:
        return False, "couldn't write rooms.txt: %s" % e
    return True, "saved"


def set_room_state(room_id, state):
    """Rewrite ONE room's state (5th field) in place. Returns (ok, why)."""
    state = str(state or "").lower()
    if state not in ROOM_STATES:
        return False, "state must be one of %s" % "/".join(ROOM_STATES)

    def edit(p):
        p[4] = state
        return p
    return _rewrite_room_line(room_id, edit)


def set_room_rules(room_id, rules):
    """Rewrite ONE room's rules (6th field) in place. rules = list/str of
    flags: bare, always, sym=XXX. Unknown flags are refused. Returns (ok, why)."""
    if isinstance(rules, str):
        rules = [x for x in rules.split(",")]
    clean = []
    for r in rules or []:
        r = str(r).strip().lower()
        if not r:
            continue
        if r in ROOM_RULE_FLAGS:
            clean.append(r)
        elif r.startswith("sym=") and r[4:].isalpha() and 1 <= len(r[4:]) <= 6:
            clean.append("sym=" + r[4:].upper())
        elif r.startswith("pivot=") and r[6:].isalnum() and 1 <= len(r[6:]) <= 6:
            # Chika's room carries pivot=NQ. The popup sends a room's WHOLE
            # rule list back when one pill is clicked, so refusing pivot= meant
            # her 24h pill could never be turned off (G, 9/17).
            clean.append("pivot=" + r[6:].upper())
        else:
            return False, "unknown rule %r (use bare, always, sym=XXX, pivot=XXX)" % r
    seen, out = set(), []
    for r in clean:
        k = r.split("=")[0]
        if k in seen:
            continue
        seen.add(k)
        out.append(r)

    def edit(p):
        p[5] = ",".join(out)
        return p
    ok, why = _rewrite_room_line(room_id, edit)
    if ok:
        apply_room_rules()
    return ok, why


def apply_room_rules():
    """rooms.txt rules → the three per-channel lists the parser reads via
    /mode. Rules count whatever the room's state: a retired room whose calls
    are relayed through an aggregator (shabs/eli → OWLS all-alerts) still
    needs its flags. Called at boot and after every rules write."""
    try:
        rooms = read_rooms()
    except Exception:                                   # noqa: BLE001
        return
    bare, dotdate, sym, pivot, ronly = [], [], {}, {}, []
    for r in rooms:
        for f in r.get("rules") or []:
            if f == "bare":
                bare.append(r["id"])
            elif f == "dotdate":
                dotdate.append(r["id"])
            elif f == "readonly":
                ronly.append(r["id"])
            elif f.startswith("pivot="):
                pivot[r["id"]] = f[6:].upper()
            elif f.startswith("sym="):
                sym[r["id"]] = f[4:].upper()
    CFG["entry_no_verb_channels"] = bare
    # ONE ROOM'S CALENDAR, NOT EVERYONE'S (9/10, Maguro in Low Key Stonks).
    # He writes the expiry with a DOT: "$slv 63c 10.16 2.35" is Oct 16 at
    # $2.35. Read without this flag the machine takes 10.16 as the PRICE and
    # the date as missing — it would bid $10.16 for a $2.35 contract and buy
    # this Friday instead of October. It is NOT folded into `bare` because
    # "MU 8/28 965c 1.26" is a perfectly ordinary price in other rooms and
    # 1.26 is also a readable January 26th. A grammar this ambiguous belongs
    # to the room that actually speaks it.
    CFG["dot_date_channels"] = dotdate
    # PIVOT ROOMS (9/10, Chika). She trades ONE instrument and writes only the
    # last digits of the level: "short 195 pivot" is NQ at 29,195. The value
    # here is the root she trades; the reader hands back her digits and the
    # expansion to a real price happens on this side, where a quote exists.
    CFG["pivot_channels"] = pivot
    # READ-ONLY ROOMS (9/10, G's call on Chika: "read-only first — log every
    # call with what we WOULD have done, trade nothing"). NOT the same as OFF:
    # off means the room is never read at all, and the point of read-only is to
    # collect a record worth judging her on. Drop the flag to arm the room.
    CFG["read_only_channels"] = ronly
    CFG["default_symbol_channels"] = sym


# ===== SELF-SERVE (test build, 9/9 evening — G: "what else can we apply this
# methodology to so I don't have to bother you?") — callers, strategy
# numbers, needs-you. Each block is one endpoint pair; delete the block and
# its popup tab to remove it. Nothing here places, cancels or sizes an
# order by itself; every write goes to settings.json the same way the
# bracket switch already does. =====
def caller_key(name):
    """'👑KingBeeAri🐝', 'kingbeeari', 'KingBeeAri (Admin)' → 'kingbeeari'."""
    import re as _re
    s = str(name or "").lower()
    s = _re.sub(r"\(.*?\)", "", s)                     # drop "(Admin)"
    s = _re.sub(r"[^a-z0-9]+", "", s)
    return s


def callers_off():
    return set(str(x) for x in (CFG.get("callers_off") or []))


def caller_stats():
    """Every trader we have ever followed, from the records: trades, wins,
    net $ (broker-reconciled ledger), alerts seen, rooms, last date."""
    out = {}

    def _blank(k, name):
        return {"key": k, "name": name, "trades": 0, "wins": 0, "losses": 0,
                "flat": 0, "net": 0.0, "verified": 0, "alerts": 0, "rooms": set(),
                "futures": 0, "last": ""}
    try:
        import ledger as _lg
        # ONE ROW PER POSITION (9/9 evening, found by G's "check Stormzy and
        # MR.TOPHAT"): days/*.json re-lists an OPEN position in every day's
        # table until it closes, so a 3-day hold arrived here as 3 fills —
        # 299 rows for 247 real positions, and Stormzy's 5 futures positions
        # read as 13. Key on caller+contract+ENTRY TIME and keep the richest
        # copy (the one that knows its exit).
        _pos = {}
        for date, r in _lg.rows(real_only=True):
            pk = (caller_key(r.get("who")), str(r.get("symbol") or ""),
                  str(r.get("strike") or ""), str(r.get("side") or ""),
                  str(r.get("expiry") or ""), str(r.get("opened_ts") or r.get("opened") or date))
            prev = _pos.get(pk)
            if prev is None or (r.get("exit_avg") not in (None, "") and prev[1].get("exit_avg") in (None, "")):
                _pos[pk] = (date, r)
        for date, r in _pos.values():
            who = str(r.get("who") or "").strip()
            k = caller_key(who)
            if k == "gian":
                continue
            # G'S OWN HAND TRADES ARE NOT A CALLER'S RECORD (9/10). 28 rows
            # here were source="webull-export-only" / manual — his Market
            # Sniper scalps, in the ledger on purpose, nobody's call. They
            # were sitting in the board's unattributed bucket adding +$383
            # to a number that is supposed to answer "is this room worth
            # paying for".
            if not k and (r.get("manual") or r.get("source") == "webull-export-only"):
                continue
            if not k:                      # pre-tagging fills: keep the money visible
                k, who = "_unattributed", "(no caller recorded — Aug 7-20, before caller tagging)"
            c = out.setdefault(k, _blank(k, who))
            # (no paper branch: build_ledger keeps paper fills OUT of
            #  master_ledger.csv entirely — 9/9, G: "delete all paper trades
            #  data from the app". account is live or unknown-but-real here.)
            if (r.get("kind") or "") == "future":
                c["futures"] += 1          # futures P&L isn't recorded (NT8 path)
            c["trades"] += 1
            pl = r.get("pl")
            try:
                pl = float(pl) if pl not in (None, "") else 0.0
            except (TypeError, ValueError):
                pl = 0.0
            c["net"] += pl
            if pl > 0:
                c["wins"] += 1
            elif pl < 0:
                c["losses"] += 1
            else:
                c["flat"] += 1             # no exit on record, or a true scratch
            if str(r.get("export_confirmed")).lower() == "true":
                c["verified"] += 1         # this row's exit/P&L is the broker's own
            if r.get("room") and r.get("room") != "?":
                c["rooms"].add(str(r["room"]))
            c["last"] = max(c["last"], str(date or ""))
        for a in _lg.alerts():
            k = caller_key(a.get("caller"))
            if not k or k == "gian":
                continue
            c = out.setdefault(k, _blank(k, a.get("caller")))
            c["alerts"] += 1
            if a.get("room"):
                c["rooms"].add(str(a["room"]))
            c["last"] = max(c["last"], str(a.get("date") or ""))
    except Exception as e:                              # noqa: BLE001
        note("CALLERS  couldn't read the records: %s" % str(e)[:120])
    off = callers_off()
    rows = []
    for c in out.values():
        c["rooms"] = sorted(c["rooms"])
        c["net"] = round(c["net"], 2)
        decided = c["wins"] + c["losses"]
        c["win_pct"] = round(100.0 * c["wins"] / decided) if decided else None
        c["per_trade"] = round(c["net"] / decided, 2) if decided else None
        c["state"] = "off" if c["key"] in off else "on"
        rows.append(c)
    # THE SCOREBOARD ORDER: money first. Never-filled callers (alerts only)
    # sit at the bottom by how often they call.
    rows.sort(key=lambda c: (0 if c["trades"] else 1, -c["net"], -c["trades"], -c["alerts"], c["key"]))
    return rows


def set_caller_state(name, state):
    k = caller_key(name)
    if not k:
        return False, "no caller name"
    if state not in ("on", "off"):
        return False, "state must be on or off"
    path = os.path.join(HERE, "settings.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return False, "settings.json unreadable"
    cur = [str(x) for x in (data.get("callers_off") or [])]
    if state == "off" and k not in cur:
        cur.append(k)
    if state == "on":
        cur = [x for x in cur if x != k]
    data["callers_off"] = cur
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.chmod(path, 0o600)
    except OSError as e:
        return False, "couldn't write settings.json: %s" % e
    CFG["callers_off"] = cur
    note("CALLERS  %s -> %s (popup switch)" % (k, state.upper()))
    return True, "saved"


def strategy_numbers():
    """The numbers a Strategy panel may show/edit, with what the last
    backtest said about each (static text, dated — a lean, not a verdict)."""
    st = CFG.get("strategy") or {}
    pb = CFG.get("pullback") or {}
    try:
        import ratchet_tiers as _rt
        arm, _lock, rung = _rt.TIERS[0][1]
    except Exception:                                   # noqa: BLE001
        arm, rung = 5.0, 2.0
    return {
        "stop_loss_pct": {"value": float(st.get("stop_loss_pct", 7.5)), "min": 2, "max": 30, "step": 0.5,
                          "label": "Born stop %", "note": "the stop every entry is born with — the ratchet's first rung and the only exit a red trade has"},
        "ratchet_arm_pct": {"value": float(arm), "min": 1, "max": 30, "step": 0.5,
                            "label": "Ratchet arms at +%  (stop → breakeven)", "note": "the gain at which the stop jumps to breakeven"},
        "ratchet_rung_pct": {"value": float(rung), "min": 0.5, "max": 20, "step": 0.5,
                             "label": "Ratchet rung % (locks another +N each +N)", "note": "each further +N% of gain locks another +N%"},
        "pullback_minutes": {"value": round(float(pb.get("timeout_seconds", 600)) / 60.0, 1), "min": 1, "max": 30, "step": 1,
                             "label": "Round-number wait (minutes)", "note": "10 vs 15 min: identical on 65 beta-name trades; $1 level beats taking the call by +$8/contract (9/9)"},
    }


def set_strategy_numbers(body):
    """Validate + write the numbers, apply live. Returns (ok, why)."""
    spec = strategy_numbers()
    vals = {}
    for k, v in (body or {}).items():
        if k not in spec:
            return False, "unknown number %r" % k
        try:
            x = float(v)
        except (TypeError, ValueError):
            return False, "%s must be a number" % k
        if not (spec[k]["min"] <= x <= spec[k]["max"]):
            return False, "%s must be between %s and %s" % (k, spec[k]["min"], spec[k]["max"])
        vals[k] = x
    if not vals:
        return False, "nothing to set"
    path = os.path.join(HERE, "settings.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return False, "settings.json unreadable"
    st = data.setdefault("strategy", {})
    pb = data.setdefault("pullback", {})
    if "stop_loss_pct" in vals:
        st["stop_loss_pct"] = vals["stop_loss_pct"]
    if "ratchet_arm_pct" in vals or "ratchet_rung_pct" in vals:
        st["ratchet_arm_pct"] = vals.get("ratchet_arm_pct", spec["ratchet_arm_pct"]["value"])
        st["ratchet_rung_pct"] = vals.get("ratchet_rung_pct", spec["ratchet_rung_pct"]["value"])
    if "pullback_minutes" in vals:
        pb["timeout_seconds"] = int(round(vals["pullback_minutes"] * 60))
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.chmod(path, 0o600)
    except OSError as e:
        return False, "couldn't write settings.json: %s" % e
    CFG["strategy"] = st
    CFG["pullback"] = pb
    apply_strategy_numbers()
    note("STRATEGY numbers set from the popup: %s" % ", ".join("%s=%g" % kv for kv in sorted(vals.items())))
    return True, "saved — live now"


def apply_strategy_numbers():
    """Push the settings numbers into the live objects (boot + every write)."""
    st = CFG.get("strategy") or {}
    try:
        import ratchet_tiers as _rt
        arm = float(st.get("ratchet_arm_pct", _rt.TIERS[0][1][0]))
        rung = float(st.get("ratchet_rung_pct", _rt.TIERS[0][1][2]))
        _rt.TIERS = ((None, (arm, 0.0, rung)),)
    except Exception:                                   # noqa: BLE001
        pass
    try:
        pb = CFG.get("pullback") or {}
        if _PULLBACK is not None:
            _PULLBACK.timeout = float(pb.get("timeout_seconds", _PULLBACK.timeout))
    except Exception:                                   # noqa: BLE001
        pass
    try:
        # M13 (12/6 audit): the born-stop % lives in three places that must
        # agree — CFG (read fresh per entry), BOOK.stop_pct (the rebase
        # pricing in _arm_stop), and each executor's stop_pct (place_stop's
        # default). This function used to sync only the ratchet tiers and
        # the pullback timeout, so a popup stop change priced born stops
        # at the new % and _arm_stop's rebase then silently replaced them
        # at the old one until restart. One write path, all three copies.
        # globals().get: at boot this runs before _sync_stop_pct is
        # defined; connect_broker re-syncs onto the fresh clients then.
        if st.get("enabled") and st.get("stop_loss_pct"):
            _pct = float(st["stop_loss_pct"])
            if BOOK is not None:
                BOOK.stop_pct = _pct
            _sync = globals().get("_sync_stop_pct")
            if _sync is not None:
                _sync(_pct)
    except Exception:                                   # noqa: BLE001
        pass


def needs_you():
    """What is waiting on G, from the bridge's side. The popup adds the
    extension's own items (silent readers, missing tabs, No Access titles)."""
    items = []
    try:
        if os.path.exists(os.path.join(HERE, "STOP")) or os.path.exists(os.path.join(HERE, "STOP.txt")):
            items.append({"what": "the STOP file is in the folder — nothing fires until it's deleted",
                          "fix": None})
        if WB is None:
            items.append({"what": "Webull is not connected — check the keys in the Keys tab"
                                  + (" (" + WB_ERROR[:80] + ")" if WB_ERROR else ""),
                          "fix": None})
        try:
            bp = real_buying_power()
            bp = float(bp) if bp is not None else None
            if bp is not None and 0 <= bp < 150:
                items.append({"what": "margin buying power is $%.0f — most calls will be refused as unaffordable (you fund Mondays)" % bp,
                              "fix": None})
        except Exception:                               # noqa: BLE001
            pass
        lapsed = [r["label"] for r in read_rooms() if r["state"] == "lapsed"]
        if lapsed:
            items.append({"what": "%d room(s) off because the subscription lapsed: %s — when you resubscribe, switch it on in Channels"
                                  % (len(lapsed), ", ".join(lapsed)), "fix": None})
        if os.path.exists(os.path.join(HERE, "bridge.restart")):
            items.append({"what": "a bridge restart is queued (bridge.restart file) — it goes at the next safe window",
                          "fix": None})
    except Exception as e:                              # noqa: BLE001
        items.append({"what": "needs-you check hit an error: %s" % str(e)[:100], "fix": None})
    return items


def load_settings():
    for name in ("settings.json", "settings.example.json"):
        p = os.path.join(HERE, name)
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                return json.load(f)
    return {}


CFG = load_settings()
EXEC = CFG.get("execution", {})
MODE = str(EXEC.get("mode", "dryrun")).lower()
if (EXEC.get("webull") or {}).get("paper_trading"):
    # 9/9: paper fills are no longer written to master_ledger.csv, so a paper
    # order placed from here would trade and leave NO record anywhere the app
    # can see. Say it at boot rather than let it be discovered in a journal.
    note("PAPER    WARNING — webull.paper_trading is ON, but paper fills are "
         "NOT recorded any more (they are kept out of master_ledger.csv on "
         "purpose). Turn it off, or expect trades with no record.")
apply_room_rules()          # rooms.txt rules → the per-channel lists (9/9)
apply_strategy_numbers()    # settings numbers → the live ratchet (9/9)
# THE MASTER SWITCH IS RETIRED — his word: "remove the main big switch since
# i want every room to act individually. its either testing or they are
# live.. just like that." Execution is decided per ORDER now (order["live"],
# set by the room's own toggle in the popup); the bridge itself always keeps
# the dry book and connects to Webull whenever keys are in. A settings.json
# still saying mode=webull is treated as dryrun so an old file can't arm
# anything by itself.
if MODE == "webull":
    MODE = "dryrun"

WB = None           # the PRIMARY Webull connection (paper if present, else live)
WB_ERROR = ""
WB_ACCOUNT = ""
# Two connections, held at once, so a live room and a paper room can run side by
# side: a live order goes to the real account, a test order to the sandbox. WB
# above points at whichever is the primary (paper while he's testing) for quotes
# and no-position calls.
WB_PAPER = None     # the sandbox client — every TEST room fills here
WB_LIVE = None      # the real-money client — only a room flipped LIVE routes here
BOOK = None         # positions.Book — what filled, what didn't, and the stops
GREEKS = None       # dxlink.GreeksBus — live delta/gamma/theta/vega/IV, or None


def _greeks_sync():
    """Keep the greeks feed subscribed to exactly what the quote bus watches.

    One integration point on purpose (9/4). The alternative — calling
    greeks.watch() from every place a position is armed, restored or adopted
    — is four more chances to forget one and end up with a trade that has no
    greeks, which is the same class of silent hole the option tape just had.
    The quote bus already knows every contract we hold, so mirror it.
    """
    seen = set()
    while True:
        try:
            time.sleep(2.0)
            # via BOOK, not a module global: QUOTES is a LOCAL of build_book,
            # so a global reference here would raise on every pass and be
            # swallowed by the except below — a loop that looks alive and
            # does nothing. BOOK.quotes is the handle that actually exists.
            _qb = getattr(BOOK, "quotes", None) if BOOK is not None else None
            if GREEKS is None or _qb is None:
                continue
            want = set(_qb.watching())
            for occ in want - seen:
                GREEKS.watch(occ)
            for occ in seen - want:
                GREEKS.unwatch(occ)
            seen = want
        except Exception:                               # noqa: BLE001
            pass        # a greeks hiccup must never disturb the order path
# More Webull accounts firing from the same bot (his ask, 8/18). Each entry:
# {"name", "client", "book"} — a full live client AND a full book of its own,
# so every extra account gets its own resting stop, ratchet, trims, and
# manual-trade protection, not a blind copy of the main account's exits.
# Empty list (nothing configured) = the bridge behaves exactly as before.
WB_EXTRA = []
# Why an extra account did NOT connect, by name — shown in the popup row so
# the answer is in his face, not buried in trades.log (8/21).
WB_EXTRA_ERR = {}
# When one login has SEVERAL accounts: the probed candidates (id + buying
# power), served to the popup as CLICKABLE choices — click one and it's
# pinned, no re-typing anything (his ask, 8/21).
WB_EXTRA_CHOICES = {}


def _sync_stop_pct(pct):
    """The bracket's stop % lives in THREE places that must agree: the Book
    (watchdog + the number it prints) and each Webull executor (which is what
    actually places the resting stop order via place_stop). Set the strategy's
    stop and the resting Webull stop drifts to its own default unless we push
    it onto every live executor too."""
    try:
        pct = float(pct)
    except (TypeError, ValueError):
        return
    for _w in [WB, WB_PAPER, WB_LIVE] + [x["client"] for x in WB_EXTRA]:
        if _w is not None:
            try:
                _w.stop_pct = pct
            except Exception:                               # noqa: BLE001
                pass
    for _x in WB_EXTRA:
        try:
            _x["book"].stop_pct = pct
        except Exception:                                   # noqa: BLE001
            pass


def build_book():
    """One book per run of this program.

    It is built in every mode, including dry run, because the question it
    answers — did that entry actually fill? — is exactly the question a dry run
    exists to answer. The book's `simulated` flag governs only positions
    with no broker behind them (pure dry run, no keys): a live position
    trades the real account and a paper position trades Webull's
    sandbox, per position, via Book._sim — neither is modelled in-house.
    """
    global BOOK, GREEKS
    # G's standing rule (Aug 2026): entries fill at the ASK for SPEED, not the
    # bid. Bidding at the bid is what left orders resting and filling a minute
    # late (or never) -- the root of the position desync. Forced onto every
    # executor at each bridge start so a stale settings.json "bid" can't undo
    # it. Trade-off he chose: pay the spread to actually get in.
    for _w in (WB, WB_PAPER, WB_LIVE):
        if _w is not None:
            try:
                _w.entry_price = "ask"
            except Exception:                           # noqa: BLE001
                pass
    # Flipping live/dry-run rebuilds this. It must not do that while something
    # is still open: the old book's watchdog is the only thing holding the stop
    # on that position, and a fresh book wouldn't know it existed. So an open
    # position keeps the book it was opened with.
    if BOOK is not None and BOOK.open_count():
        note("keeping the position book — %d still open, so the stop on it "
             "stays where it is" % BOOK.open_count())
        # M21 (12/6 audit): keeping the BOOK must not keep the dead
        # client's plumbing. connect_broker built NEW clients before
        # calling here; the kept book, quote bus and alert tape still
        # held the OLD client's bound ask_bid_many and the new clients
        # never got the shared Budget attached — after a key rotation
        # the bus silently died on the old credentials. The book-keeping
        # decision and the plumbing decision are independent: rewire.
        try:
            BOOK.wb = WB
            _qb = getattr(BOOK, "quotes", None)
            if _qb is not None and WB is not None:
                _qb._fetch_many = WB.ask_bid_many
                for _cli in (WB, WB_LIVE, WB_PAPER):
                    if _cli is not None:
                        _cli.budget = _qb.budget
                        _stream = getattr(BOOK, "stream", None)
                        if _stream is not None:
                            _cli.stream = _stream
            _tape = getattr(BOOK, "alert_tape", None)
            if _tape is not None and WB is not None:
                _tape._fetch_many = WB.ask_bid_many
        except Exception:                               # noqa: BLE001
            pass
        return
    w = EXEC.get("webull", {}) or {}
    # The test account is now UNLIMITED, on purpose. Nothing gets refused for
    # money; instead the book keeps the high-water mark of cash tied up at
    # once, because "how much would I actually need to fund this" is the
    # question the test days exist to answer, and a cap answers a different
    # one. In live mode there's no pretend account at all — Webull is the
    # authority on what you have.
    BOOK = positions.Book(
        WB, note,
        stop_pct=float(w.get("stop_loss_pct", 20)),
        fill_seconds=float(w.get("entry_fill_seconds", 180)),
        poll_seconds=float(w.get("fill_poll_seconds", 5)),
        simulated=(MODE != "webull"),
        unlimited=(MODE != "webull"))
    BOOK.save_day = save_day
    # v3.5.0 BLOCK C (9/2, G: "do everything now"): ONE budget every Webull
    # call draws from (300/60s, 5% held back), and a QUOTE BUS that fetches
    # every watched contract in ONE batched call per sweep (~300ms) instead
    # of one call per position per poll. If the batched shape is refused,
    # ask_bid_many falls back to per-contract calls and says so once; the
    # watchdog additionally falls back to a direct quote whenever the bus
    # has nothing fresh, so the bus can never be the reason a stop is blind.
    try:
        from quote_bus import Budget, QuoteBus
        BUDGET = Budget()
        for _cli in (WB, WB_LIVE, WB_PAPER):
            if _cli is not None:
                _cli.budget = BUDGET
        QUOTES = QuoteBus(WB.ask_bid_many, budget=BUDGET, log=print)
        QUOTES.start()
        BOOK.quotes = QUOTES
        try:                     # OPTION TAPE: only record of our contracts' prints
            QUOTES.record_to(os.path.join(HERE, "option_tape.csv"))
        except Exception:                               # noqa: BLE001
            pass
        note("QUOTE BUS on — one batched quote call per second (Webull: 60/min, 20 contracts each), one budget for all calls")
        # STREAM BUS (9/2, G: "stream all data from the best source we can"):
        # Webull pushes stock/ETF prices over MQTT. Attach one StockStream
        # to every client so stock_price() answers from the push (3s fresh)
        # and only falls back to HTTP when nothing fresh is in hand.
        try:
            from stream_bus import StockStream
            _wcfg = ((CFG.get("execution") or {}).get("webull") or {})
            STREAM = StockStream(_wcfg.get("app_key", ""), _wcfg.get("app_secret", ""),
                                 log=print)
            STREAM.start()
            BOOK.stream = STREAM   # M21: reconnect rewire reads it here
            for _cli in (WB, WB_LIVE, WB_PAPER):
                if _cli is not None:
                    _cli.stream = STREAM
            for _s in ("SPY", "QQQ", "IWM", "NVDA", "TSLA", "AAPL", "AMD", "META",
                       "AMZN", "MSFT", "GOOGL", "NFLX"):
                STREAM.watch(_s)
            QUOTES._und_price = STREAM.price     # stamp sweeps with the underlying
            note("STREAM on — stock/ETF prices pushed over MQTT (options stay on the 1/s bus)")
        except Exception as _se:                        # noqa: BLE001
            note("STREAM off (%s) — HTTP stock prices as before" % str(_se)[:80])
        # GREEKS (9/4, G: "greeks data ... to understand breathing room").
        # tastytrade streams delta/gamma/theta/vega/IV per tick over DXLink.
        # It is a DATA feed only — Webull still executes, `execution.broker`
        # is untouched. Entirely optional: no tastytrade keys, or a delayed
        # (unfunded) token, and this stays off and says why. It can never
        # break an order path, and it adds NO pip dependency — dxlink.py is
        # stdlib only, on purpose (the 9/2 pin incident).
        try:
            _tt = (CFG.get("execution") or {}).get("tastytrade") or {}
            if _tt.get("client_secret") and _tt.get("refresh_token"):
                import broker as _bk2
                from dxlink import GreeksBus as _GB
                _ttc = _bk2.get_broker(CFG, "tastytrade")
                GREEKS = _GB(lambda: _ttc.quote_token(), log=print,
                             tape=os.path.join(HERE, "greeks_tape.csv"))
                # SHADOW QUOTE STREAM (9/7). Webull cannot stream option
                # quotes at all, so every bid/ask we own is a 1/sec poll
                # against a 60/min door. DXLink carries Quote events on the
                # socket we are already holding for greeks — free, no new
                # key, no new connection.
                #
                # NOTHING READS IT YET. It tapes beside the Webull-polled
                # tape so `quote_shadow.py` can say how far apart they are
                # on OUR contracts, and whether a stop would have fired at a
                # different moment. Promotion needs that evidence; a new
                # quote source under a live exit path does not get switched
                # on the night before an open.
                GREEKS.want_quotes = bool(
                    _tt.get("stream_quotes", True))
                if GREEKS.want_quotes:
                    GREEKS.quote_tape_to(os.path.join(HERE,
                                                      "quote_shadow.csv"))
                GREEKS.start()
                BOOK.greeks = GREEKS
                threading.Thread(target=_greeks_sync, daemon=True, name="greeks_sync").start()
                note("GREEKS on — tastytrade DXLink (data only; Webull still "
                     "places every order)%s"
                     % (" · shadow quote stream taping to quote_shadow.csv"
                        if GREEKS.want_quotes else ""))
        except Exception as _ge:                        # noqa: BLE001
            GREEKS = None
            note("GREEKS off (%s) — quotes and stops unaffected" % str(_ge)[:90])
        # ALERT TAPE (9/11, G: "record every alerted contract with real
        # bid/ask"). In six weeks 326 contracts were called and 37 were
        # bought; 136 of the refusals were purely BUYING POWER. Every one of
        # those 289 was thrown away, so scoring them means MODELLING a price
        # instead of reading one — and Webull keeps no option tick history to
        # go back for. This is a SECOND, SLOW lane: open positions keep the
        # fast bus and the whole order reserve, and this one takes a single
        # batched call every 30s (2/min on top of the fast bus's 57/min,
        # against a door of 60/min), speeding to 5s only when the fast bus
        # has nothing open and is therefore spending nothing. It stands down
        # for five minutes on a 429 and refuses to run at all if batched
        # quotes stop working.
        try:
            import quote_bus as _qbm
            from alert_tape import AlertRecorder as _AR

            def _batch_proven():
                """Is ONE call for twenty symbols actually ONE call?

                ask_bid_many falls back to per-contract quotes when the
                batched shape is refused. That fallback is 20 requests where
                this lane budgets for 1 — the exact shape that blows the
                60/min door. So the lane reads the client's own memory of
                whether batching works and stops dead if it ever does not.
                """
                for _c in (WB, getattr(WB, "quote_client", None)):
                    if _c is not None and getattr(_c, "_warned_no_batch", False):
                        return False
                return True

            def _opt_open():
                try:
                    from market_hours import is_open as _io
                    return bool(_io("option"))
                except Exception:                       # noqa: BLE001
                    return True     # cannot tell: behave as before, it is 2/min

            ALERT_TAPE = _AR(
                WB.ask_bid_many, BUDGET, quotes=QUOTES,
                und_price=getattr(QUOTES, "_und_price", None),
                greeks=GREEKS, healthy=_batch_proven, is_open=_opt_open,
                log=print, order_reserve=_qbm.ORDER_RESERVE)
            ALERT_TAPE.record_to(os.path.join(HERE, "alert_tape.csv"),
                                 os.path.join(HERE, "alert_meta.csv"))
            _restored_alerts = ALERT_TAPE.restore_today()
            ALERT_TAPE.start()
            # Hung off the BOOK on purpose rather than kept as a module
            # global: QUOTES is a LOCAL of this function, and _greeks_sync
            # already learned that a global reference here raises on every
            # pass and gets swallowed — a loop that looks alive and does
            # nothing. BOOK.alert_tape is the handle that actually exists.
            BOOK.alert_tape = ALERT_TAPE
            note("ALERT TAPE on — every alerted contract's real bid/ask to "
                 "alert_tape.csv, one batched call every 30s (5s when nothing "
                 "is open). Orders and open positions always come first%s."
                 % (("; restored %d contract(s) after restart" % _restored_alerts)
                    if _restored_alerts else ""))
        except Exception as _ae:                        # noqa: BLE001
            note("ALERT TAPE off (%s) — refused alerts stay unrecorded, "
                 "nothing else changes" % str(_ae)[:90])
    except Exception as _qe:                            # noqa: BLE001
        BOOK.quotes = None
        note("QUOTE BUS off (%s) — per-position quotes as before" % str(_qe)[:80])
    # Clear the paper/dry-run book at NY midnight so the popup starts each day
    # clean; live (real-money) holds are never touched. Default ON.
    BOOK.reset_paper_daily = bool((CFG.get("execution") or {}).get("reset_paper_daily", True))
    # ANTI-CLIP off unless he turns it on (9/4). Plain ladder only, so the
    # next weeks of recorded trades are one clean sample instead of two.
    BOOK.anticlip = bool((CFG.get("strategy") or {}).get("anticlip", False))
    # Two-connection routing: a live position is managed on the real account, a
    # paper one on the sandbox. broker_for defaults everything not-explicitly-
    # live to paper, so the real account is never touched by accident.
    BOOK.broker_resolver = broker_for
    # Manual-vs-bot guard: anything bigger than the bot would ever trade
    # (1 contract in, a couple after adds) is HIS hand trade — never adopted,
    # so a room's "all out" can never sell it. Tune with execution.adopt_max_qty.
    BOOK.adopt_max_qty = int((CFG.get("execution") or {}).get("adopt_max_qty", 3))

    # Lets the book recognise an already-expired option (adopt-skip + purge).
    def _exp_date(e):
        from webull_options import expiry_to_date as _e2d
        import datetime as _d
        return _d.date.fromisoformat(str(_e2d(e)))
    BOOK.expiry_parser = _exp_date

    # Adopted positions need a real OCC symbol or the TP/trim watchdog is
    # blind (the 8/11 NVDA +20% that never fired).
    def _occ_build(sym, side, strike, expiry):
        # occ.build takes the side in whatever form the rooms wrote it and
        # refuses what it cannot read, so the old
        #   kind = "CALL" if str(side).upper().startswith("C") else "PUT"
        # dance — copy-pasted at five call sites to stay on the right side
        # of a function that silently returned PUT — is gone. (9/7)
        from occ import build
        from webull_options import expiry_to_date
        return build(sym, expiry_to_date(expiry), side, strike)
    BOOK.occ_builder = _occ_build
    # Points x multiplier for adopted futures (MNQ 2, NQ 20, ES 50...).
    BOOK.fut_mult = FUT_MULT
    # Honest fills + his two tactics, read from settings (all default OFF).
    BOOK.realistic = realism_on()
    BOOK.fee_option = fee_per("option")
    BOOK.fee_future = fee_per("future")
    _lad_on, _lad_keep, _lad_rungs = ladder_cfg()
    BOOK.ladder_on = _lad_on
    BOOK.ladder_keep = _lad_keep
    BOOK.ladder_rungs = _lad_rungs
    _abe_on, _abe_pct, _abe_frac = auto_be_cfg()
    BOOK.auto_be_on = _abe_on
    BOOK.auto_be_pct = _abe_pct
    BOOK.auto_be_frac = _abe_frac
    # One-click bracket strategy — LIVE-safe: 1 contract in, a stop born with
    # the order at -stop_loss_pct, and from there the ratchet. Applies on top
    # of everything else; when it's on, that's the plan.
    _strat = (CFG.get("strategy") or {})
    # G's standing rule: the one-click bracket must ALWAYS come up ON when the
    # bridge starts. On 8/10 it booted OFF and left live positions with no stop.
    # build_book() runs only at startup, so forcing it here sets the BOOT state
    # (protected every time) while turning it OFF from the popup mid-session
    # still works.
    #
    # THE RATCHET IS THE ONLY EXIT (9/17). The hard take-profit close — sell
    # everything the instant gain hit +take_profit_pct — was removed: it
    # contradicted "their trigger, our entry, the ratchet's exit" and nothing
    # had run it since 8/15.
    _strat["enabled"] = True
    _strat.setdefault("stop_loss_pct", 10.0)
    _strat.setdefault("ratchet_enabled", True)
    CFG["strategy"] = _strat
    BOOK.ratchet_on = bool(_strat.get("ratchet_enabled", True))
    BOOK.stop_pct = float(_strat.get("stop_loss_pct", 10.0))
    _sync_stop_pct(BOOK.stop_pct)
    if BOOK.ratchet_on:
        # Arm/first-lock/step are READ off ratchet_tiers.TIERS — the function
        # that owns them — never recomputed or typed here, so this banner
        # cannot describe a ladder the bot is not running.
        _arm, _first, _step = _rt.TIERS[-1][1]
        _lock_txt = "BREAKEVEN" if abs(_first) < 1e-9 else ("+%.0f%%" % _first)
        note("STRATEGY forced ON at bridge start: 1 contract, -%.1f%% stop to "
             "start, then at +%.1f%% the stop goes to %s and every "
             "further +%.1f%% locks another %.1f%% — "
             "never sells outright, never comes back red once it locks"
             % (BOOK.stop_pct, _arm, _lock_txt, _step, _step))
    else:
        note("STRATEGY forced ON at bridge start: 1 contract, -%.1f%% stop — "
             "and the RATCHET IS OFF (strategy.ratchet_enabled=false), so a "
             "winner has NO exit but that stop" % BOOK.stop_pct)
    if MODE != "webull":
        note("test account: unlimited. Nothing is refused for money — instead "
             "I keep the most cash that was ever tied up at once, which is the "
             "number that tells you what funding this really takes.")


def _extra_month_now():
    import eastern
    return eastern.now().strftime("%Y-%m")


def _extra_active(x):
    """May this extra account take NEW entries right now? (His model, 8/20:
    the accounts are subscription-based — a toggle plus a month stamp. Flip
    it ON and it's paid through the END of the current month; when the month
    rolls over it EXPIRES by itself until it's flipped on again.) Exits,
    trims and stop management always keep working on anything already held —
    an expired subscription must never strand an open position."""
    nm = x.get("name")
    for a in (EXEC.get("webull_extra_accounts") or []):
        if str(a.get("name") or "").strip()[:24] == nm:
            if not a.get("enabled", True):
                return False
            return str(a.get("paid_month") or "") == _extra_month_now()
    return False


def _extra_state_path(name):
    safe = "".join(ch if (ch.isalnum() or ch in "-_") else "_"
                   for ch in str(name))[:32] or "acct"
    return os.path.join(HERE, "state-%s.json" % safe)


def _connect_extras():
    """More Webull accounts firing from the same bot (his ask, 8/18): every
    LIVE order — options and futures — mirrors 1:1 onto each account listed
    in execution.webull_extra_accounts, and each account runs its own full
    book: its own fill-watch, its own resting stop and ratchet, its own trims,
    its own adoption/protection of hand trades, and journal rows tagged with
    the account's name. TEST/paper rooms never touch these accounts.
    With the list empty this whole feature is dormant."""
    global WB_EXTRA
    old = {x["name"]: x for x in WB_EXTRA}
    fresh = []
    import copy
    for acc in (EXEC.get("webull_extra_accounts") or []):
        name = str(acc.get("name") or "acct%d" % (len(fresh) + 2)).strip()[:24]
        if not acc.get("enabled", True):
            continue
        if not (acc.get("app_key") and acc.get("app_secret")):
            note("ACCT %s skipped — no keys saved for it yet" % name)
            continue
        # Same rule as the main book: never rebuild under an open position —
        # the old book's watchdog is the only thing holding its stop.
        if name in old and old[name]["book"].open_count():
            fresh.append(old[name])
            note("ACCT %s kept as-is — %d position(s) still open on it"
                 % (name, old[name]["book"].open_count()))
            continue
        try:
            from webull_options import WebullOptions
            c = copy.deepcopy(CFG)
            wx = c.setdefault("execution", {}).setdefault("webull", {})
            wx["app_key"] = acc["app_key"]
            wx["app_secret"] = acc["app_secret"]
            wx["paper_trading"] = False
            # A login with SEVERAL margin accounts needs to be told which one
            # (8/21: L's login had two). The popup's optional account-id field
            # lands here; empty keeps the automatic pick.
            if acc.get("account_id"):
                wx["account_id"] = str(acc["account_id"]).strip()
            cli = WebullOptions(c)
            acct_no = cli.connect()
            if getattr(cli, "paper", False):
                note("ACCT %s NOT connected — its keys came up paper, and the "
                     "extra accounts are live-only" % name)
                continue
            cli.entry_price = "ask"     # same standing rule as every executor
            if WB_LIVE is not None:
                cli.quote_client = WB_LIVE   # one OPRA feed prices them all
            w = EXEC.get("webull", {}) or {}
            bk = positions.Book(
                cli, note,
                stop_pct=float(w.get("stop_loss_pct", 20)),
                fill_seconds=float(w.get("entry_fill_seconds", 180)),
                poll_seconds=float(w.get("fill_poll_seconds", 5)),
                simulated=False, unlimited=False)
            bk.save_day = save_day
            bk.broker_resolver = lambda pos, _c=cli: _c
            bk.adopt_max_qty = int(
                (CFG.get("execution") or {}).get("adopt_max_qty", 3))
            if BOOK is not None:
                bk.expiry_parser = BOOK.expiry_parser
                bk.occ_builder = BOOK.occ_builder
            bk.fut_mult = FUT_MULT
            _st = (CFG.get("strategy") or {})
            bk.ratchet_on = bool(_st.get("ratchet_enabled", True))
            bk.stop_pct = float(_st.get("stop_loss_pct", 10.0))
            try:
                cli.stop_pct = bk.stop_pct
            except Exception:                           # noqa: BLE001
                pass
            # Its own memory file, so ITS swings survive a restart too.
            try:
                with open(_extra_state_path(name), encoding="utf-8") as f:
                    d = json.load(f)
                bk.restore_state(d.get("state") or {},
                                 d.get("date") == today_str())
                bk.purge_stale_futures(note)
            except Exception:                           # noqa: BLE001
                pass
            fresh.append({"name": name, "client": cli, "book": bk})
            WB_EXTRA_ERR.pop(name, None)
            WB_EXTRA_CHOICES.pop(name, None)
            note("ACCT %s connected — Webull account %s now mirrors every "
                 "LIVE order with its own stops and its own book"
                 % (name, acct_no))
        except Exception as e:                          # noqa: BLE001
            msg = str(e)
            # The "several accounts on one login" wall (8/21, L's login had
            # two MARGIN accounts): don't just refuse — PROBE each candidate
            # and report its buying power, so the popup row itself says which
            # id to paste. This runs once per connect attempt, not per trade.
            if "more than one" in msg.lower():
                try:
                    import re as _re
                    from webull_options import WebullOptions as _WO
                    ids = _re.findall(r"([A-Z0-9]{16,})\s*\(", msg)
                    choices = []
                    for _aid in ids[:4]:
                        try:
                            c2 = copy.deepcopy(CFG)
                            w2 = c2.setdefault("execution", {}).setdefault(
                                "webull", {})
                            w2["app_key"] = acc["app_key"]
                            w2["app_secret"] = acc["app_secret"]
                            w2["paper_trading"] = False
                            w2["account_id"] = _aid
                            _c2 = _WO(c2)
                            _c2.connect()
                            _bp = _c2.buying_power()
                            choices.append({"id": _aid,
                                            "bp": (round(float(_bp), 0)
                                                   if _bp is not None
                                                   else None)})
                        except Exception as _e2:        # noqa: BLE001
                            choices.append({"id": _aid, "bp": None,
                                            "err": str(_e2)[:60]})
                    WB_EXTRA_CHOICES[name] = choices
                    msg = ("this login has %d accounts — CLICK the one to "
                           "trade from:" % len(ids))
                except Exception:                       # noqa: BLE001
                    pass
            WB_EXTRA_ERR[name] = msg[:240]
            note("ACCT %s NOT connected — %s" % (name, msg[:220]))
    WB_EXTRA = fresh


AI_KEY_OK = None
AI_KEY_STATUS = "unverified"


def probe_ai_key():
    """Check provider availability without confusing a failure with a missing key."""
    global AI_KEY_OK, AI_KEY_STATUS
    key = ((EXEC.get("ai_reader") or {}).get("api_key") or "").strip()
    if not key:
        AI_KEY_OK, AI_KEY_STATUS = None, "missing"
        return
    try:
        import requests
        r = requests.post("https://api.anthropic.com/v1/messages",
                          headers={"x-api-key": key,
                                   "anthropic-version": "2023-06-01",
                                   "Content-Type": "application/json"},
                          json={"model": "claude-haiku-4-5-20251001",
                                "max_tokens": 1,
                                "messages": [{"role": "user", "content": "hi"}]},
                          timeout=(4, 8))
        AI_KEY_OK = bool(200 <= r.status_code < 300)
        # Inspect error text only to classify it; never log or return provider bodies.
        try:
            error = r.json().get("error", {})
            detail = str(error.get("message", "")).lower() if isinstance(error, dict) else ""
        except Exception:
            detail = ""
        if AI_KEY_OK:
            AI_KEY_STATUS = "verified"
        elif r.status_code == 401:
            AI_KEY_STATUS = "authentication_failed"
        elif any(term in detail for term in ("credit balance", "insufficient credit", "billing", "purchase credits")):
            AI_KEY_STATUS = "billing"
        elif r.status_code == 429:
            AI_KEY_STATUS = "rate_limited"
        elif r.status_code == 403:
            AI_KEY_STATUS = "access_denied"
        elif r.status_code >= 500:
            AI_KEY_STATUS = "service_unavailable"
        else:
            AI_KEY_STATUS = "request_failed"
        note("AI READ  saved key check: %s (HTTP %s)" % (AI_KEY_STATUS, r.status_code))
    except Exception:
        AI_KEY_OK, AI_KEY_STATUS = None, "connection_failed"
        note("AI READ  saved key could not be checked — connection unavailable")


TS_KEY_OK = None      # None = never probed; True/False = Topstep's last answer


def probe_topstep_key():
    """Actually LOG IN to TopstepX with the saved username+key (his ask,
    8/17: a green '✓ Topstep connected' he can trust, like the Webull one).
    One request, cached until the credentials change."""
    global TS_KEY_OK
    ts = (CFG.get("futures_brokers") or {}).get("topstep") or {}
    user = str(ts.get("username") or "").strip()
    key = str(ts.get("api_key") or "").strip()
    if not (user and key):
        TS_KEY_OK = None
        return
    try:
        import requests
        base = str(ts.get("base_url") or "https://api.topstepx.com").rstrip("/")
        r = requests.post(base + "/api/Auth/loginKey",
                          json={"userName": user, "apiKey": key},
                          timeout=(4, 8))
        j = r.json() if r.status_code == 200 else {}
        TS_KEY_OK = bool(j.get("token"))
        note("TOPSTEP  key %s for %s"
             % ("VERIFIED — connected" if TS_KEY_OK
                else "REFUSED (errorCode %s) — check username/key on the "
                     "TopstepX API page" % j.get("errorCode"), user))
    except Exception as e:                              # noqa: BLE001
        TS_KEY_OK = None
        note("TOPSTEP  couldn't verify the key (%s) — network, not the key"
             % str(e)[:80])


def reload_settings():
    """Pick up the keys having been typed in while the bridge was running, so you
    don't have to restart it to see that they're in."""
    global CFG, EXEC
    CFG = load_settings()
    EXEC = CFG.get("execution", {})
    EXEC["mode"] = MODE          # the running mode wins; the file may be behind


def save_mode(new_mode):
    """Flip live/dry-run and write it down, so restarting the bridge doesn't
    quietly put you back where you were an hour ago.

    Only settings.json is touched, and only the one field. Your keys are left
    exactly as they are — this switch is about whether they get used, not about
    what they are."""
    global MODE
    path = os.path.join(HERE, "settings.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        # No settings.json yet, or it's unreadable. Flip in memory so the button
        # still does something, but say plainly that it won't survive a restart.
        MODE = new_mode
        CFG.setdefault("execution", {})["mode"] = new_mode
        return False, ("switched to %s for now, but there's no readable "
                       "settings.json to write it to — START HERE, 2, and it "
                       "will stick next time." % new_mode.upper())

    data.setdefault("execution", {})["mode"] = new_mode
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.chmod(path, 0o600)
    except OSError as e:
        return False, "couldn't write settings.json: %s" % e

    MODE = new_mode
    CFG.setdefault("execution", {})["mode"] = new_mode
    return True, "saved"


def _restart_onto_disk():
    """Re-exec when possible; let the existing bridge watchdog recover Windows
    execv failures only when that watchdog is actually running. The dispatch
    gate and saved day state are handled by the caller before reaching here.
    """
    try:
        os.execv(sys.executable, [sys.executable, os.path.join(HERE, "bridge.py")])
    except OSError as error:
        if os.name == "nt":
            try:
                command = ("$p=Get-CimInstance Win32_Process -Filter \"Name='cmd.exe'\" "
                           "| Where-Object { $_.CommandLine -like '*_bridge_loop.bat*' } "
                           "| Select-Object -First 1; if ($p) { exit 0 } else { exit 1 }")
                supervised = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-Command", command],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=5, check=False).returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                supervised = False
            if supervised:
                note("CODE     Windows execv failed (%s); supervised bridge "
                     "will restart this process" % error)
                os._exit(0)
        raise


def today_str():
    return datetime.now(ET).strftime("%Y-%m-%d")


# The date the scoreboard currently belongs to. The bridge runs 24/7 now, so
# midnight has to actually mean something: without this, Wednesday's two wins
# were still on Thursday's scoreboard and "the day" was really two days.
CUR_DAY = None


def roll_day():
    """Called before every day-file write and every /fills poll. The moment
    the New York date changes, yesterday's scoreboard is retired — its file
    is already complete on disk — and today starts at zero."""
    global CUR_DAY
    d = today_str()
    if CUR_DAY is None:
        CUR_DAY = d
    elif d != CUR_DAY:
        CUR_DAY = d
        if BOOK is not None:
            BOOK.new_day()


STATE_PATH = os.path.join(HERE, "state.json")
# F11 (9/11 audit): guards write_json_atomic's temp-file naming and the
# backup-then-publish sequence — see that function's docstring.
_WRITE_LOCK = threading.Lock()
_WRITE_SEQ = 0
_REQUEST_JOURNAL = RequestJournal(os.path.join(HERE, "requests.sqlite3"))


def write_json_atomic(path, payload, backup=False):
    """Write JSON so a crash can never leave a HALF file. (9/7)

    `open(path, "w")` TRUNCATES FIRST. Every state file here was written that
    way, which means a crash, a power cut or a kill between the truncate and
    the flush leaves an empty or half-written file. And `load_state` catches
    the parse error and returns SILENTLY — so the bridge boots believing it
    holds nothing while real positions sit at the broker with no ratchet and
    no stop management. That is the worst failure this file can have and it
    left no trace.

    Write to a sibling temp file, force it to the platter, then rename.
    `os.replace` is atomic on Windows and POSIX: readers see either the old
    complete file or the new complete file, never a torn one.

    ``backup=True`` keeps ONE ``.bak`` beside the file — only state.json,
    because load_state reads it back. Day files never got read back from a
    .bak, so they minted nine days/*.json.bak for nothing (9/15).

    F11 (9/11 audit): the temp file used to be one fixed name, path+".tmp",
    shared by EVERY writer of that path with no lock between them. Two
    concurrent writers (save_state and save_day both fire off the same
    events) could both finish writing to that one shared temp file, then
    the first to reach the final rename consumed it — and the SECOND
    writer's own os.replace(tmp, path) then raised FileNotFoundError,
    because the file it thought it still owned was already gone. A unique
    temp name per call removes the sharing; the lock removes the race in
    which order the backup-then-publish steps land.
    """
    global _WRITE_SEQ
    with _WRITE_LOCK:
        _WRITE_SEQ += 1
        tmp = "%s.tmp.%d.%d" % (path, threading.get_ident(), _WRITE_SEQ)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f)
            f.flush()
            os.fsync(f.fileno())    # the rename is only atomic if it landed
        try:
            if backup and os.path.exists(path):
                _bak = path + ".bak"
                _bak_tmp = "%s.tmp.%d.%d" % (
                    _bak, threading.get_ident(), _WRITE_SEQ)
                try:
                    shutil.copy2(path, _bak_tmp)
                    os.replace(_bak_tmp, _bak)
                except OSError:
                    try:
                        os.remove(_bak_tmp)
                    except OSError:
                        pass
        except OSError:
            pass
        os.replace(tmp, path)


def save_state():
    """The book's memory, written beside every day file. This is what lets a
    swing trade survive a bridge restart — and what stops a mid-day restart
    from wiping the morning off the scoreboard."""
    if BOOK is None:
        return
    try:
        write_json_atomic(STATE_PATH,
                          {"date": today_str(), "state": BOOK.export_state()},
                          backup=True)
    except OSError:
        pass
    # Every extra account's book remembers its own swings the same way.
    for _x in WB_EXTRA:
        try:
            write_json_atomic(_extra_state_path(_x["name"]),
                              {"date": today_str(),
                               "state": _x["book"].export_state()},
                              backup=True)
        except Exception:                               # noqa: BLE001
            pass


def load_state():
    """Read the book's memory back.

    IT SHOUTS NOW (9/7). This used to swallow a corrupt file and return —
    so a torn state.json booted an EMPTY book while real positions sat at
    the broker, and nothing anywhere said so. A missing file on a fresh
    install is normal and stays quiet; a file that exists and will not parse
    is an emergency, and it tries the .bak before giving up.
    """
    if BOOK is None:
        return
    d = None
    for _p, _what in ((STATE_PATH, "state.json"),
                      (STATE_PATH + ".bak", "state.json.bak")):
        try:
            with open(_p, encoding="utf-8") as f:
                d = json.load(f)
            if _what.endswith(".bak"):
                note("STATE    state.json would not parse — recovered the "
                     "previous copy from state.json.bak. CHECK YOUR OPEN "
                     "POSITIONS against Webull before trusting the popup.")
            break
        except OSError:
            continue                    # not there; fresh install is fine
        except ValueError:
            note("STATE    %s is CORRUPT (half-written). Trying the backup. "
                 "If nothing loads, the book starts EMPTY and anything you "
                 "are holding will have no stop management until it is "
                 "adopted from the account." % _what)
            continue
    if d is None:
        return
    BOOK.restore_state(d.get("state") or {}, d.get("date") == today_str())
    # Day-old adopted futures the broker can't confirm are ghosts — his
    # "why is it holding MESU6, MNQU6?" (8/17). Cleared once per boot.
    try:
        BOOK.purge_stale_futures(note)
    except Exception:                                   # noqa: BLE001
        pass


# S6 (12/6 latency audit): parsed day files cached by (mtime, size).
# save_day re-read and re-parsed EVERY day file on every event to
# rebuild journal.csv — 44ms at 90 days, growing all year. Only today's
# file changes between events; the rest are served from this cache.
# Byte-identical output from identical inputs.
_JOURNAL_DAY_CACHE = {}


def _journal_all_rows():
    """[(date, row), ...] across every days/*.json, oldest first."""
    rows = []
    fresh = {}
    for fn in sorted(os.listdir(DAYS)):
        if not fn.endswith(".json"):
            continue
        path = os.path.join(DAYS, fn)
        try:
            st = os.stat(path)
        except OSError:
            continue
        stamp = (st.st_mtime_ns, st.st_size)
        hit = _JOURNAL_DAY_CACHE.get(fn)
        if hit is not None and hit[0] == stamp:
            day_rows = hit[1]
        else:
            try:
                with open(path, encoding="utf-8") as f:
                    d = json.load(f)
            except (OSError, ValueError):
                continue
            day_rows = [(d.get("date", fn[:-5]), r)
                        for r in (d.get("table") or [])]
        fresh[fn] = (stamp, day_rows)
        rows.extend(day_rows)
    _JOURNAL_DAY_CACHE.clear()
    _JOURNAL_DAY_CACHE.update(fresh)
    return rows


def save_day():
    """Write today's whole trading day to days/YYYY-MM-DD.json, every time
    anything changes.

    This is the backtesting record: who called what, what you paid, every
    partial sale, how each trade ended, and what the day cost to be in. It's
    rewritten on every event rather than saved at some end-of-day moment,
    because a bridge that crashes at 11am should still leave the morning on
    disk. The popup's "previous days" view reads these files; so can
    replay.py."""
    if BOOK is None:
        return
    roll_day()
    save_state()
    try:
        os.makedirs(DAYS, exist_ok=True)
        path = os.path.join(DAYS, today_str() + ".json")
        _tbl = BOOK.table()
        # Extra accounts' trades land in the same day file, each row tagged
        # with the account's name — that's what fills the journal's
        # "account" column so he can see per-account results.
        for _x in WB_EXTRA:
            try:
                for _r in _x["book"].table():
                    _rr = dict(_r)
                    _rr["account"] = _x["name"]
                    _tbl.append(_rr)
            except Exception:                           # noqa: BLE001
                pass
        # Atomic, same reason as save_state: this file is rewritten on EVERY
        # event, so it is the one most likely to be mid-write when something
        # dies — and it is the backtesting record for the whole day.
        write_json_atomic(path, {"date": today_str(), "mode": MODE,
                                 "table": _tbl, "wallet": BOOK.wallet()})
    except OSError:
        pass        # a full disk must never take down the trading path
    # journal.csv — the same record flattened to one line per trade, all days,
    # openable in Excel: who called it, the contract, every exit, how it
    # ended, and whether YOU closed it at Webull yourself.
    try:
        import csv
        import datetime as _dt
        allrows = _journal_all_rows()

        def _hhmm(t):
            if not t:
                return ""
            return _dt.datetime.fromtimestamp(t).strftime("%H:%M")

        with open(os.path.join(HERE, "journal.csv"), "w", newline="",
                  encoding="utf-8-sig") as f:
            w = csv.writer(f)
            # Built for filtering (his ask, 8/17): options fill "side"
            # (CALL/PUT), futures fill "direction" (LONG/SHORT), P&L also as
            # a percent, "exit_by" says what pulled the trigger (room call /
            # bot stop / bot take-profit / you at Webull), and "signal" is
            # the alert word for word.
            w.writerow(["date", "room", "caller", "symbol", "side", "direction",
                        "contract", "qty", "avg_in", "exits", "P&L", "P&L %",
                        "max run-up %", "max drawdown %",
                        "opened", "closed", "status", "exit_by",
                        "account", "signal"])
            for date, r in allrows:
                is_call = str(r.get("side") or "").upper().startswith("C")
                ct = ""
                side_col = ""
                direction = ""
                if r.get("strike") is not None:
                    ct = "%s%s %s" % (r.get("strike"), "C" if is_call else "P",
                                       r.get("expiry") or "")
                    side_col = "CALL" if is_call else "PUT"
                elif r.get("kind") == "future":
                    ct = "futures"
                    direction = ("SHORT" if int(r.get("direction") or 1) < 0
                                 else "LONG")
                ex = "; ".join(
                    "%s@%s%s" % (e.get("qty"), e.get("price"),
                                 "" if e.get("pl") is None
                                 else " (%+.0f)" % e["pl"])
                    for e in (r.get("exits") or []))
                pl_pct = r.get("pl_pct")
                hi = r.get("hi_pct")
                lo = r.get("lo_pct")
                w.writerow([date, r.get("room") or "", r.get("who") or "?",
                            r.get("symbol") or "", side_col, direction, ct,
                            r.get("qty") or 0,
                            r.get("avg") if r.get("avg") is not None else "",
                            ex, r.get("pl"),
                            ("%+.1f%%" % pl_pct) if pl_pct is not None else "",
                            ("%+.1f%%" % hi) if hi is not None else "",
                            ("%+.1f%%" % lo) if lo is not None else "",
                            _hhmm(r.get("opened")), _hhmm(r.get("closed")),
                            r.get("state") or "",
                            r.get("exit_by") or "",
                            r.get("account")
                            or ("live" if r.get("live") else "paper"),
                            r.get("raw") or ""])
    except Exception:                                   # noqa: BLE001
        pass    # the journal must never take down the trading path

    # master_ledger.csv — ONE central file (9/9). journal.csv above reads
    # "table" only, and table truncates: on 9/8 it dropped 6 of 12 fills
    # (Aristotle's AMD 515C among them). The ledger unions table ∪
    # wallet.trades, merges duplicates field-by-field, cross-checks every
    # row against trades.log FILLED, and surfaces broker fills that never got
    # a journal row. Deterministic full rebuild, atomic swap, ~100 ms.
    try:
        import build_ledger as _bl
        _bl.refresh()
    except Exception:                                   # noqa: BLE001
        pass    # the ledger must never take down the trading path

    # master_alerts.csv — every alert and what happened to it (9/9): the
    # taken side from telemetry.csv, the declined side from trades.log via
    # misses.py, filled ones linked to their ledger row. Same guarantees.
    try:
        import build_alerts as _ba
        _ba.refresh()
    except Exception:                                   # noqa: BLE001
        pass    # the alerts file must never take down the trading path


def tkey(order):
    """The book's key for the trade this order is about: who called it, the
    ticker, and the CONTRACT (strike/side/expiry) when the order names one.
    Brett's SPY 225C and Brett's SPY 230C are two different trades now too
    (F03, 9/11 audit) — a bare close with no contract gets empty fields
    here on purpose; find_key()'s find_by_symbol() fallback resolves those
    by symbol alone."""
    return positions.key_of(order.get("trader"), order.get("symbol"),
                            order.get("strike"), order.get("side"),
                            order.get("expiry"))


def describe(o):
    bits = [o.get("action", "?"), o.get("symbol", "?")]
    if o.get("trader"):
        bits.append("(%s's call)" % o["trader"])
    if o.get("strike"):
        bits.append("%s%s" % (o["strike"], "C" if o.get("side") == "CALLS" else "P"))
    if o.get("expiry"):
        bits.append(str(o["expiry"]))
    bits.append("x%s" % o.get("qty", 1))
    if o.get("limit"):
        bits.append("@ %.2f" % float(o["limit"]))
    if o.get("reenter"):
        bits.append("(and straight back in)")
    return " ".join(bits)


def entry_words(ticket):
    """How an entry gets described back to the browser.

    It deliberately never says "bought". Your bid sitting on the book is an
    offer, and on the fast ones nobody takes it. The popup finds out what
    became of it from /fills a few seconds later, not from this line.
    """
    side = "C" if str(ticket.get("side", "")).upper().startswith("C") else "P"
    return ("bid is in at %.2f on %s %s%s — you're not in it until somebody "
            "sells to you" % (float(ticket.get("limit") or 0),
                              ticket.get("symbol"), ticket.get("strike"), side))


def exit_price(order, key):
    """(price, note) — what one contract sold for on a dry run.

    Nothing was really sold, so this has to be worked out, and it decides
    whether the pretend account moves at all. Three sources, best first:

      1. The live bid. Selling means hitting the bid, so that is the price —
         never the ask, which you would not get. The watchdog has been writing
         down the last one it saw on every poll.
      2. Their posted percentage on their running average. "all out @ 45%" off
         an average they've built to 2.66 means the contract was worth 3.86.
         That is a real number about the market, and comparing it against YOUR
         fill is what shows the cost of getting in late.
      3. Nothing. Then it says so and leaves the balance alone, because a
         made-up exit price turns the one number he's checking into fiction.
    """
    if BOOK is None:
        return None, ""
    p = BOOK.info(key) or {}
    # Futures exits are priced off THEIR dollars: "Target hit $1700 a
    # contract" means the market moved 1700/mult points your way from your
    # entry. No quote feed exists yet, so his number is the honest one — and
    # with no number, the trade stays unsettled rather than guessed at.
    if p.get("kind") == "future":
        fill = p.get("fill") or p.get("their_price")
        usd = order.get("usd")
        if usd not in (None, "") and fill is not None:
            mult = float(p.get("mult") or 1.0)
            dirn = int(p.get("direction") or 1)
            return (round(float(fill) + dirn * float(usd) / mult, 4),
                    " at their $%.0f a contract" % float(usd))
        return None, ""
    # Ask right now, at the moment they called it. This is the whole answer to
    # "how much did that actually make" — not their percentage, not the last
    # thing the watchdog happened to see five seconds ago, but what the contract
    # was worth when the message landed.
    if WB is not None and p.get("occ"):
        try:
            _ask, bid, _row = WB.ask_bid(p["occ"])
            if bid:
                return float(bid), ""
        except Exception:                                   # noqa: BLE001
            pass                # fall through to the older numbers below
    bid = p.get("last_bid")
    if bid:
        return float(bid), " (last quote I saw)"
    pct = order.get("pct")
    theirs = p.get("their_avg") or p.get("their_price")
    if pct not in (None, "") and theirs:
        return round(float(theirs) * (1 + float(pct) / 100.0), 2), \
            " at their %+.0f%%" % float(pct)
    return None, ""


def implied_add_price(pos, new_avg):
    """The reverse math. They held n units averaging a, added one more, and
    posted the new average — so the one they just bought cost
    new_avg*(n+1) - a*n. 2.88 becoming 2.55 means the add went off at 2.22.

    That number is a fact about the market, not about their account: it's what
    the contract genuinely traded at the moment they added, which is exactly
    why it's the right price to bid. Returns None whenever the arithmetic
    can't be trusted — no starting average, or an answer at or below zero,
    which means the message didn't mean what it looked like it meant.
    """
    if not new_avg or not pos:
        return None
    a = pos.get("their_avg") or pos.get("their_price")
    if not a:
        return None
    n = max(1, int(pos.get("their_units") or 1))
    x = float(new_avg) * (n + 1) - float(a) * n
    if x < 0.02:
        return None
    return round(x, 2)


def find_key(order):
    """Which trade is this order about. The trader's own first; failing that,
    the only live trade in that ticker — but ONLY when that trade is this same
    trader's, or unattributed, or this order named no trader. A DIFFERENT named
    trader's percentage must never resolve onto your position (8/19: KingBeeAri's
    bare "10%" closed stockguy007's AAPL swing because this fell through to "the
    only AAPL, any trader"). Failing all that, the trader key as-is (reads as
    "not in it" downstream, and says so)."""
    key = tkey(order)
    if BOOK is None or BOOK.state_of(key) is not None:
        return key
    # HIS HAND TRADES ARE INVISIBLE TO A ROOM'S CALL (9/2, G: "how do they
    # manage to close them? they shouldn't"). This is the door they came
    # through: an adopted "?|SPY" of his read as "unattributed", and any
    # trader's "out SPY" was handed to it. rooms=True leaves them out.
    others = BOOK.find_by_symbol(order.get("symbol"), rooms=True)
    if len(others) == 1:
        cand = others[0]
        want = str(order.get("trader") or "").strip().lower()
        # key is "who|SYM|strike|side|expiry" (F03, 9/11) — who is always
        # the FIRST field now, never rsplit's "everything but the last".
        owner = cand.split("|", 1)[0]
        if not want or owner in ("", "?") or owner == want:
            return cand
        # a different named trader — don't hijack their trade
    return key


# ---- NO-OTM rule (his call, 8/20, replacing the 8/19 "3 strikes ITM"): -----
# No contract is bought OUT of the money. A called strike that's already ATM
# or ITM is bought exactly as called, at the caller's price cap. A called
# strike that's OTM snaps to the NEAREST qualifying strike (ATM or first ITM,
# quote-verified so it actually exists) — and since that contract costs more
# than their OTM one, the price cap comes off and the entry pays the ask.
# Applies to every options entry, every ticker, every expiry.
def _no_otm_translate(order, client):
    """Rewrite an OTM order['strike'] to the nearest ATM/ITM strike. Returns a
    note string when it translated, None when the strike already qualifies or
    the rule can't be applied. Never raises — trouble leaves the caller's
    strike untouched.

    OFF BY DEFAULT SINCE 9/4 — G: "I wanna go back to the original contract
    that the actual person emitting the alert is pointing out. Just choose
    the contract that is calling. Don't modify it."

    Why it mattered enough to switch off: this rule had rewritten a caller's
    strike **72 times**, and it always pulled toward the money. The result
    was that EVERY trade the bot took was at-the-money — all nine trades with
    a recorded underlying sat within +/-1% of their strike. That made the
    ratchet impossible to tune by moneyness, because there was no OTM or ITM
    sample to compare: the machine only ever produced one kind of trade.

    It also threw away the caller's own price (`limit = None`), because their
    premium priced a DIFFERENT strike than the one being bought. So a call
    for a $2.41 contract became a $4.05 one at a different delta (INTC, 9/4).

    Turn it back on with execution.translate_strikes = true in settings.json.
    """
    try:
        if not (CFG.get("execution") or {}).get("translate_strikes", False):
            return None          # trade what they called, untouched
        if order.get("action") not in ("OPEN", "ADD"):
            return None
        if order.get("kind") in ("future", "equity"):
            return None
        sym = str(order.get("symbol") or "").upper()
        if order.get("strike") is None or not sym:
            return None
        # An ADD onto something already held buys MORE OF THAT CONTRACT.
        if order.get("action") == "ADD" and BOOK is not None:
            held = BOOK.info(tkey(order)) or {}
            if held.get("strike") is not None:
                order["strike"] = held["strike"]
                return None
        # 0/1DTE ONLY (9/4, G's call after TB22's INTC 9/18). This rule exists
        # because a far-OTM strike on a contract that expires TODAY is a
        # lottery ticket — no time for the stock to travel, so the closer
        # rung is the honest version of their trade. From 2 days out that
        # reasoning stops holding: TB22 called a 9/18 100C at $2.41, this
        # translated it to a 96C and paid $4.05 — 68% more money at a
        # different delta, so when his call ran +10% ours sat at -4%.
        # From 2 DTE out we buy the strike the room actually said.
        #
        # Counted in SESSIONS, not calendar days — on a Friday the next
        # expiry is Monday, three calendar days away but ONE trading day.
        # A calendar count would quietly switch this rule off every Friday.
        try:
            from webull_options import expiry_to_date as _e2d_o, HOLIDAYS as _HOL
            import datetime as _dt_o
            _exp_o = _dt_o.date.fromisoformat(
                str(_e2d_o(order.get("expiry"))))
            _cur, _sess = _dt_o.date.today(), 0
            while _cur < _exp_o and _sess < 2:
                _cur += _dt_o.timedelta(days=1)
                if _cur.weekday() <= 4 and _cur.isoformat() not in _HOL:
                    _sess += 1
            if _sess >= 2:
                return None      # 2+ sessions out: their strike, their price
        except Exception:                       # noqa: BLE001
            pass                 # unreadable expiry -> fall through as before
        px = None
        for _c in (client, WB_LIVE, WB):
            if _c is None:
                continue
            try:
                px = _c.stock_price(sym)
            except Exception:                   # noqa: BLE001
                px = None
            if px:
                break
        if not px:
            return None      # can't judge moneyness — the call stands as-is
        px = float(px)
        old = float(order.get("strike"))
        is_call = str(order.get("side") or "").upper().startswith("C")
        # Already ATM or ITM? Then it's THEIR contract, THEIR price — done.
        if (is_call and old <= px) or ((not is_call) and old >= px):
            return None
        from webull_options import expiry_to_date, occ_symbol
        import datetime as _dt
        import math
        exp = _dt.date.fromisoformat(str(expiry_to_date(order.get("expiry"))))
        kind = "CALL" if is_call else "PUT"
        _q = client or WB_LIVE or WB

        def _quotes(cand):
            try:
                occ = occ_symbol(sym, exp.isoformat(), kind, cand)
                ask, bid, _r = _q.ask_bid(occ)
                return ask is not None or bid is not None
            except Exception:                   # noqa: BLE001
                return False

        # ONE STRIKE OTM is allowed now (his call, 8/24: "1 strike above is
        # good" — the old snap-to-ITM was buying $750 contracts off $300
        # calls on Mag7 names). Find the first OTM rung beyond the stock:
        # smallest quoted strike above px on a call, largest below on a put.
        # Their strike AT that rung stands as called; anything deeper snaps
        # TO the rung — cheap, and still the closest thing to their intent.
        first_otm = None
        _steps = set()
        for inc in (0.5, 1.0, 2.5, 5.0):
            base = (math.floor(px / inc) + 1 if is_call
                    else math.ceil(px / inc) - 1) * inc
            c = round(base, 2)
            # skip rungs that land ATM/ITM by rounding
            if c > 0 and ((is_call and c > px) or ((not is_call) and c < px)):
                _steps.add(c)
        for cand in sorted(_steps, reverse=not is_call):
            if _quotes(cand):
                first_otm = cand
                break
        if first_otm is not None and                 ((is_call and old <= first_otm + 1e-9)
                 or ((not is_call) and old >= first_otm - 1e-9)):
            return None      # within one strike OTM — their contract stands
        best = first_otm
        why = "1 strike OTM"
        if best is None:
            # No OTM rung quotes — fall back to the old inward walk (ATM/ITM),
            # quote-verified. TWLO 2440C (8/21) lives in this branch.
            cands = set()
            for inc in (0.5, 1.0, 2.5, 5.0):
                base = (math.floor(px / inc) if is_call
                        else math.ceil(px / inc)) * inc
                for step in range(0, 4):
                    c = round(base - step * inc if is_call
                              else base + step * inc, 2)
                    if c > 0:
                        cands.add(c)
            for cand in sorted(cands, reverse=is_call):
                if _quotes(cand):
                    best = cand
                    break
            why = "nearest qualifying"
        if best is None:
            note("NO-OTM   %s — %g%s is too far OTM (stock %.2f) but no "
                 "closer strike answered a quote; the caller's strike stands"
                 % (sym, old, "C" if is_call else "P", px))
            return None
        order["strike"] = best
        order["limit"] = None       # their premium priced their OTM strike
        return ("NO-OTM   %s: their %g%s was too far OTM (stock %.2f) -> %s "
                "%g%s"
                % (sym, old, "C" if is_call else "P", px, why,
                   best, "C" if is_call else "P"))
    except Exception as _e:                     # noqa: BLE001
        try:
            note("NO-OTM   %s — check skipped (%s)"
                 % (order.get("symbol"), str(_e)[:80]))
        except Exception:                       # noqa: BLE001
            pass
        return None


def plan_exit(order, key):
    """Work out whether there is anything to sell, before anything is sent.

    This is the whole reason the book exists. Sitting on the bid, an entry can
    still be resting — or can never have filled at all — by the time the room
    posts their trim. Selling on either of those sends an order for contracts
    you don't own. Only the book knows which, so it gets asked first, and what
    it says about size beats what the browser thinks.

    Returns (go_ahead, claimed, reply). `claimed` means the book handed this
    position over to us and is expecting to be told how it ended.
    """
    sym = str(order.get("symbol", "")).upper()
    # THE GATE (9/2): whatever key the resolvers landed on, if it is HIS
    # hand trade the answer is no. Belt to find_key's braces — a room's exit
    # that names his exact contract resolves straight to "?|SYM" without
    # ever asking find_key.
    if BOOK.is_hand_trade(BOOK.info(key)):
        note("EXIT     %s — that's YOUR own trade (hand-placed, adopted off "
             "the account); a room's call can't close it. Nothing sent." % sym)
        return False, False, (True,
            "that %s is your own hand trade — rooms can't close or trim it, "
            "so nothing was sent." % sym)
    st = BOOK.state_of(key)
    if st is None:
        # Nothing on record. Usually this bridge was restarted mid-day, so the
        # browser remembers a position this program never saw. Sending the
        # exit is the right call — the worst case is Webull refusing a sell of
        # something you don't hold, which is a message, not a loss.
        #
        # PHANTOM EXIT (9/2): unless the entry hunt for this exact contract is
        # still armed and waiting for its pullback. Nothing was ever bought,
        # so this is a retraction of the hunt — the same shape as RETRACT.
        # 9/2 11:13: Midas's NVDA 225C 9/4 close fired while the hunt was
        # still waiting for $225 (it later timed out unfilled); Webull
        # refused the sell with a 417 covered-call error.
        if _PULLBACK is not None:
            try:
                if _PULLBACK.cancel_order(order):
                    return False, False, (True,
                        "%s's entry hunt was still waiting for the pullback — "
                        "stood it down instead of selling a contract you "
                        "never bought." % sym)
            except Exception:                           # noqa: BLE001
                pass
        # NOT ON THE BOOK = NOT THE BOT'S TO SELL (9/2 evening). The old
        # "send it anyway, the worst case is a 417" was written before the
        # state photo (positions survive restarts) and before he scalped
        # SPY/QQQ 0DTE in size in the SAME account the rooms call all day.
        # A contract the book has no record of is either nothing (417 noise,
        # 11:13 NVDA today) or HIS hand position — and a sell of "1" against
        # his 12-lot is a real loss, not a message. Adopted positions ARE on
        # the book, so a room's named exit still reaches them.
        note("EXIT     %s — not on the book (no bot position in that "
             "contract), so nothing was sent. If it's yours, it stays yours."
             % sym)
        return False, False, (True,
            "you're not in %s on the bot's book, so nothing was sent." % sym)

    if st == positions.WORKING:
        held = BOOK.cancel_entry(key, "their exit landed before your bid filled")
        if not held:
            return False, False, (True,
                "your bid on %s never filled, so there was nothing to sell. "
                "It's been pulled and you're flat on it." % sym)
        st = BOOK.state_of(key)

    if st != positions.FILLED:
        return False, False, (True,
            "you're not in %s (%s), so nothing was sent." % (sym, st))

    if not BOOK.claim(key):
        return False, False, (True,
            "%s is already being closed — the stop got there first." % sym)

    held = BOOK.qty_of(key)
    asked = int(order.get("qty") or 1)
    if held and held != asked:
        note("size: the browser said %d on %s, you actually hold %d — selling "
             "what you hold" % (asked, sym, held))
        order["qty"] = held
    return True, True, None


def _expiry_recently_past(exp):
    """'' or a reason string. "7/31" read on Aug 3 is 3 days dead — refuse.
    "1/15" read in August most recently passed ~200 days ago, which means
    the caller means NEXT January — roll forward, allow. The line between
    the two is 60 days: nobody posts a two-month-old weekly by accident and
    means it. Unparseable dates return '' — the SDK's contract resolution
    is the authority on formats this doesn't know."""
    import eastern
    try:
        s = str(exp).strip()
        m = None
        for fmt in ("%m/%d/%Y", "%m/%d/%y", "%m/%d"):
            try:
                if fmt == "%m/%d":
                    # Python 3.15 will stop guessing a year for "m/d"
                    # (DeprecationWarning today): pin this year explicitly;
                    # the roll-forward logic below still fixes January.
                    m = datetime.strptime("%s/%d" % (s, eastern.now().year), "%m/%d/%Y")
                else:
                    m = datetime.strptime(s, fmt)
                break
            except ValueError:
                continue
        if m is None:
            return ""
        today = eastern.now()
        if "%Y" in fmt or "%y" in fmt:
            d = m.date()
            days = (today.date() - d).days
            return ("expired %d day(s) ago" % days) if days > 0 else ""
        # Month/day only: how long ago did it most recently pass?
        d = m.replace(year=today.year).date()
        if d > today.date():
            return ""                       # later this year — fine
        days = (today.date() - d).days
        if days == 0:
            return ""                       # 0DTE, expires today — fine
        if days <= 60:
            return "expired %d day(s) ago" % days
        return ""                           # long past = next year's date
    except Exception:                       # noqa: BLE001
        return ""


def _futures_brokers_safe():
    """The futures-broker config for the popup, with every password/secret
    stripped — the browser sees which brokers are on and the non-secret fields
    (account name, folder, demo flag), never a credential."""
    fb = CFG.get("futures_brokers") or {}
    out = {"webull": bool(fb.get("webull"))}
    nt = fb.get("ninjatrader") or {}
    out["ninjatrader"] = {"enabled": bool(nt.get("enabled")),
                          "account": nt.get("account", ""),
                          "incoming_dir": nt.get("incoming_dir", ""),
                          "atm_template": nt.get("atm_template", "")}
    # tradovate removed 9/4 (never carried an order) — see props.py
    tv = {}
    out["tradovate"] = {"enabled": False,
                        "username": tv.get("username", ""),
                        "demo": bool(tv.get("demo")),
                        "has_password": bool(tv.get("password"))}
    ts = fb.get("topstep") or {}
    out["topstep"] = {"enabled": bool(ts.get("enabled")),
                      "username": ts.get("username", ""),
                      "base_url": ts.get("base_url", "https://api.topstepx.com"),
                      "has_password": bool(ts.get("api_key")),
                      # keys saved at all, and whether TopstepX actually
                      # ACCEPTED them (probe_topstep_key) — the popup's
                      # green box keys off these (8/17).
                      "keys_in": bool(ts.get("api_key") and ts.get("username")),
                      "verified": TS_KEY_OK}
    # Extra Webull accounts (8/18): what's configured and which of those the
    # bridge actually logged in to — the popup's green checks key off this.
    _live = {x["name"]: x for x in WB_EXTRA}
    out["webull_extras"] = []
    for a in (EXEC.get("webull_extra_accounts") or []):
        _nm = str(a.get("name") or "").strip()[:24]
        _bp = None
        if _nm in _live:
            try:      # cached ~8s inside the client — cheap on the 4s poll
                _bp = _live[_nm]["client"].buying_power()
            except Exception:                           # noqa: BLE001
                _bp = None
        out["webull_extras"].append(
            {"name": _nm,
             "enabled": bool(a.get("enabled", True)),
             "keys_in": bool(a.get("app_key") and a.get("app_secret")),
             "connected": _nm in _live,
             "why": WB_EXTRA_ERR.get(_nm, ""),
             "choices": WB_EXTRA_CHOICES.get(_nm, []),
             "buying_power": _bp,
             "paid_month": str(a.get("paid_month") or ""),
             "month_now": _extra_month_now(),
             "active": (bool(a.get("enabled", True))
                        and str(a.get("paid_month") or "")
                        == _extra_month_now())})
    return out


def _book_futures(order, key, claimed=False):
    """Keep the book in step for a futures order that went to a prop broker
    (NinjaTrader) rather than Webull. Webull's own path updates the
    book itself; this covers the prop legs so a NinjaTrader-only trader still
    sees the position open, trim down, and close on the room's calls."""
    if BOOK is None:
        return
    act = order.get("action")
    if act in ("OPEN", "ADD"):
        BOOK.entry_sent(order, {"order_id": None, "occ": None,
                                "limit": order.get("limit"), "bid": None,
                                "ask": None, "qty": int(order.get("qty") or 1),
                                "live": True})
    elif act == "TRIM":
        held = int((BOOK.info(key) or {}).get("qty") or 0)
        if held > 0:
            BOOK.trim(key, 1, None, "their trim (futures) —")
    elif act == "CLOSE":
        # H1 sub-fix (12/6): plan_exit already claimed this close on the
        # main book; a second claim returns False and the finish was
        # skipped, stranding the position FILLED+closing.
        if claimed or BOOK.claim(key):
            import positions
            BOOK.finish(key, positions.CLOSED,
                        "closed on their call (futures)", price=None)


_RECENT_COIDS = {}          # coid -> (timestamp, (ok, msg)) — retry dedup
# F10 (9/11 audit): the dict above was read (checked for a prior result) and
# written (recorded the result) with no lock between the two, and nothing
# claimed a coid until AFTER _place_impl() returned — so two concurrent
# requests carrying the same coid both saw "no prior" and both dispatched
# a real order. _RECENT_LOCK + _INFLIGHT close that: the SECOND caller for
# a coid now blocks on the first one's own Event instead of racing it.
_RECENT_LOCK = threading.Lock()
_INFLIGHT = object()        # sentinel: "claimed, dispatch not finished yet"
# ONE contract, ONE entry, 20 seconds (8/25, the UBER triple-buy): the same
# spoken line hit from three relays ~1s apart and the extension's echo-lock
# set too late while the AI reads were still running — three real buys.
# This is the bridge-side backstop every path must pass: an OPEN for a
# contract that was accepted in the last 20s is the echo, whoever sent it.
POSTCHECK_AT = [0.0]        # when the last postcheck ran (error window)
_RECENT_CONTRACTS = {}      # "SYM|side|strike|expiry" -> timestamp


def _err_count_since(ts):
    """How many broker errors the SDK logged since ts. Cheap tail read.
    9/11: it used to ignore ts and count every error in the last 200 KB,
    so POSTCHECK's "N broker errors since the last trade" was a lifetime
    number, not a window. Each SDK error line carries its own
    "YYYY-MM-DD HH:MM:SS,mmm" stamp (local time) — count only the ones
    stamped after ts."""
    if not ts:
        return 0
    try:
        p = os.path.join(HERE, "webull_api.log")
        size = os.path.getsize(p)
        with open(p, "rb") as f:
            f.seek(max(0, size - 200000))
            tail = f.read().decode("utf-8", "replace")
        since = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))
        n = 0
        for line in tail.splitlines():
            if "get_response exception" not in line:
                continue
            m = re.search(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", line)
            if m is None or m.group(1) >= since:
                n += 1
        return n
    except Exception:                                   # noqa: BLE001
        return 0
_IMG_SEEN = {}              # sha1(images+caption) -> (ts, verdict)  (24h)

# THE READER TAPE (9/8, G: "i need to see them in order to help you analize").
# One chronological, human-readable file of everything the ears heard and the
# eyes saw, with what the parser made of each. Voice lines arrive from the
# extension via POST /reads; vision reads are written here directly. It is for
# G's review — the trading path never reads it — so it must never block or
# raise. reads.py prints it nicely.
READS_LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reads.log")
_READS_LOCK = threading.Lock()

# WHOP LANE HEARTBEAT (9/10). _whop_loop.bat used to guess whether the
# "Sniper Whop" Chrome window was alive by matching --profile-directory in
# the process list — Chrome's single-instance/shared-process behavior made
# that unreliable (it relaunched every ~60-70s, found live 9/10 13:00 from
# whop-loop.log spamming). This is the honest signal instead: background.js's
# whopSelfHeal() pings here every watch-build tick (~30s) ONLY when it's
# actually running in the whop lane, so "how long since the whop lane last
# checked in" is a fact, not a guess from outside the process.
_WHOP_ALIVE_AT = [0.0]


def tape_read(kind, room, who, heard, action="", symbol="", strike=None,
              side="", extra=""):
    """Append one line. kind: 'voice' | 'vision'. Never raises."""
    try:
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        icon = "🎙" if kind == "voice" else "📸"
        verdict = ""
        if action:
            verdict = "%s %s%s%s" % (action, symbol or "",
                                     (" " + str(strike)) if strike not in (None, "") else "",
                                     (" " + str(side)[:1]) if side else "")
        else:
            verdict = "-"
        heard = str(heard or "").replace("\n", " ").strip()
        line = "%s %s %-22s %-6s | %-24s | %s%s\n" % (
            ts, icon, str(room or "")[:22], str(who or "")[:6],
            verdict[:24], heard[:220],
            ("   [%s]" % str(extra)[:80]) if extra else "")
        with _READS_LOCK:
            with open(READS_LOG, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception:                                       # noqa: BLE001
        pass
# WHOP_FEED* removed 9/8 (dead whop-api reader deleted).
                            # means delivering, never just "a key exists"
                            # (8/30: key valid but member reads are walled;
                            # tabs must never stand down for a dead feed)


# --- round-number pullback (HIS strategy, 8/11/26) ---------------------------
# Two entry modes now, chosen PER ROOM in the popup: "instant" (the normal
# at-the-ask fill) and "pullback" (wait for the stock to touch the next whole
# dollar, then buy). The paper-force is LIFTED (his call, 8/17): a pullback
# entry now spends whatever the room's own TESTING/LIVE toggle says, exactly
# like an instant entry — RN wait on a LIVE room is real money.
_PULLBACK = None
_DISPATCH_GATE = threading.RLock()


def _pullback_streamed(sym):
    """Is the underlying's price coming from the MQTT push right now?"""
    try:
        st = getattr(WB, "stream", None) or getattr(WB_LIVE, "stream", None)
        return bool(st is not None and st.price(sym))
    except Exception:                                   # noqa: BLE001
        return False


def _pullback_quote(sym):
    """Underlying stock price, borrowed from whichever client can answer."""
    last = None
    for c in (WB_LIVE, WB, WB_PAPER):
        if c is None:
            continue
        fn = getattr(c, "stock_price", None)
        if not callable(fn):
            continue
        try:
            return fn(sym)
        except Exception as e:                          # noqa: BLE001
            last = e
    raise RuntimeError(str(last) if last else "no Webull connection for stock quotes")


def _ratchet_live():
    try:
        import ratchet_tiers as _rt
        born, arm, step = _rt.live_spacing()
        first = float(_rt.TIERS[-1][1][1])
        return {"born": born, "arm": arm, "first_lock": first, "step": step}
    except Exception:                                   # noqa: BLE001
        return {}


def _pullback_too_early(now=None):
    """-> "" when a round-number wait may arm, else the sentence that says why
    not. The cutoff is pullback.no_entries_before ("HH:MM" Eastern, default
    10:00); "", "off" or an unreadable value turns it off rather than
    guessing a time."""
    raw = str((CFG.get("pullback") or {}).get("no_entries_before", "10:00")
              ).strip().lower()
    if raw in ("", "off", "none", "false", "0"):
        return ""
    try:
        hh, mm = raw.split(":")
        cutoff = int(hh) * 60 + int(mm)
    except ValueError:
        return ""
    if now is None:
        import eastern
        now = eastern.now()
    if now.hour * 60 + now.minute < cutoff:
        return ("no round-number entries before %s ET — it is %s. Skipped on "
                "purpose; nothing was sent."
                % (raw, now.strftime("%H:%M")))
    return ""


def _pullback_enter(order):
    # F09 (9/11 audit): checked here too, not just in do_POST and inside
    # _place_impl — this fires from the pullback watcher's OWN thread,
    # minutes after the alert, with no HTTP request in between. STOP
    # dropped in the folder while a level was still being waited on used
    # to do nothing once it finally printed.
    if _stop_file_set():
        note("BLOCKED  pullback entry for %s held — the STOP file is here"
             % order.get("symbol"))
        return False, "the STOP file is in the folder — nothing fires"
    o = dict(order)
    o.pop("entry_mode", None)     # so it can't loop back into the watcher
    # live flag carries through from the room's own toggle now (8/17) —
    # the paper-force ("live"=False) is gone, his call.
    # At the touch, CROSS THE ASK (his call, 8/17): "change it to the ask
    # just in case — i would do market order but webull doesnt let you."
    # Waiting for the pullback already earned the discount; when the level
    # prints he wants the fill, not a resting bid that watches the bounce.
    o["price_mode"] = "ask"
    with _DISPATCH_GATE:
        return _place_impl(o)


def _pullback_close(order, why):
    # F09 (9/11 audit): same STOP guard as _pullback_enter — this also
    # fires from the watcher's own thread, not through do_POST.
    if _stop_file_set():
        note("BLOCKED  pullback exit for %s held — the STOP file is here"
             % order.get("symbol"))
        return False, "the STOP file is in the folder — nothing fires"
    # LIVE FLAG CARRIES THROUGH (9/2). This used to hardcode live=False while
    # _pullback_enter passed the room's own toggle — so a REAL entry got a
    # PAPER exit, which fell into the "test room, paper execution is off"
    # branch and sent nothing. 9/2 11:35: SPY 766C 9/3 filled for real at
    # 2.18, the stock stop hit at 11:43, the exit was refused as paper, and
    # he had to close it by hand at 1.87 (-$31). An exit must always route to
    # the same account the entry went to — the position is real either way.
    with _DISPATCH_GATE:
        return _place_impl({
            "action": "CLOSE", "symbol": order.get("symbol"),
            "side": order.get("side"), "strike": order.get("strike"),
            "expiry": order.get("expiry"), "trader": order.get("trader"),
            "kind": order.get("kind") or "option",
            "live": bool(order.get("live")),
            "raw": "pullback exit: " + str(why), "source": "pullback"})


_UNDER_STOP_LOCK = threading.Lock()
_UNDER_STOP_THREADS = {}


def _ensure_underlying_stop_watch(order):
    """Start at most one stock-level stop watcher for this exact position."""
    key = find_key(order)
    if not key:
        return False
    with _UNDER_STOP_LOCK:
        old = _UNDER_STOP_THREADS.get(key)
        if old is not None and old.is_alive():
            return False
        th = threading.Thread(
            target=_underlying_stop_watch, args=(dict(order), key),
            name="under-stop:%s" % str(order.get("symbol") or "").upper(),
            daemon=True)
        _UNDER_STOP_THREADS[key] = th
        th.start()
    return True


def _underlying_stop_watch(order, _wkey=None):
    """UNDERLYING hard stop for an OPTIONS position (his INTC alert, 8/18):
    'BTO INTC 115C @ 0.77, stop loss under 97 hard stop' — the 97 is INTC
    THE STOCK, not the premium. This watches the stock and closes the
    option the moment it crosses the level: calls close at/below the stop,
    puts at/above. Stands down by itself when the position is gone (their
    exit, the premium bracket, or you at Webull got there first)."""
    sym = str(order.get("symbol") or "").upper()
    stop = float(order.get("their_stop") or 0)
    side = str(order.get("side") or "").upper()
    if not (sym and stop > 0):
        return
    _wkey = _wkey or find_key(order)
    is_call = side.startswith("C")
    note("UNDER-STOP %s: watching the STOCK — the option closes if %s "
         "prints %s %.2f (their hard stop)"
         % (sym, sym, "at/under" if is_call else "at/over", stop))
    misses = 0
    try:
        while True:
            time.sleep(2.0)
            # An accepted entry normally spends time WORKING before it fills.
            # Stay armed through that phase; only a terminal/missing position
            # ends this watcher. This also lets startup restore the watcher.
            try:
                _pp = BOOK.info(_wkey) if BOOK is not None else None
            except Exception:                           # noqa: BLE001
                _pp = None
            if not _pp:
                return
            _pst = _pp.get("state")
            if _pst == positions.WORKING:
                continue
            if _pst != positions.FILLED or int(_pp.get("qty") or 0) <= 0:
                return
            order.update(side=_pp.get("side"), strike=_pp.get("strike"),
                         expiry=_pp.get("expiry"), live=bool(_pp.get("live")),
                         trader=_pp.get("who") or order.get("trader"))
        # LIVE LEVEL (8/29, "351 new stop loss"): the trader moves their
        # stop mid-trade; the book carries the current number and this
        # watcher follows it instead of the level it was born with.
            try:
                if _pp.get("their_stop"):
                    _ns = float(_pp["their_stop"])
                    if _ns > 0 and abs(_ns - stop) > 1e-9:
                        note("UNDER-STOP %s: their stop MOVED %.2f -> %.2f — "
                             "following it" % (sym, stop, _ns))
                        stop = _ns
            except Exception:                           # noqa: BLE001
                pass
            try:
                px = float(_pullback_quote(sym))
                misses = 0
            except Exception as e:                      # noqa: BLE001
                misses += 1
                if misses >= 30:    # report each sustained outage, keep trying
                    note("UNDER-STOP %s: stock quotes have not answered for "
                         "about a minute (%s) — watcher is still retrying; "
                         "the premium bracket also remains in place."
                         % (sym, str(e)[:60]))
                    misses = 0
                continue
            hit = (px <= stop) if is_call else (px >= stop)
            if hit:
                note("UNDER-STOP %s: the stock printed %.2f — through their "
                     "%.2f hard stop. Closing the option now."
                     % (sym, px, stop))
                try:
                    ok, why = _pullback_close(
                        order, "underlying hard stop %.2f hit (stock at %.2f)"
                        % (stop, px))
                except Exception as e:                  # noqa: BLE001
                    ok, why = False, str(e)
                if ok:
                    return
                note("UNDER-STOP %s: close not confirmed (%s) — watcher "
                     "remains armed and will retry." % (sym, str(why)[:80]))
    finally:
        with _UNDER_STOP_LOCK:
            if _UNDER_STOP_THREADS.get(_wkey) is threading.current_thread():
                _UNDER_STOP_THREADS.pop(_wkey, None)


def pullback_manager():
    global _PULLBACK
    if _PULLBACK is None:
        pcfg = (CFG.get("pullback") or {})
        _PULLBACK = _pullback.Pullback(
            _pullback_quote, _pullback_enter, _pullback_close, note,
            timeout_seconds=float(pcfg.get("timeout_seconds", 300)),
            poll_seconds=float(pcfg.get("poll_seconds", 2)),
            # Entry wait polls every second (his ask, 8/17) — the touch is
            # the whole game there. Management keeps the calmer 2s above.
            entry_poll_seconds=float(pcfg.get("entry_poll_seconds", 1)),
            # True when the MQTT push has a fresh price for this symbol, in
            # which case the hunt polls at entry_poll_streamed instead — the
            # closest thing to a broker-side "trigger at $761" that Webull's
            # option API actually allows (9/3).
            streamed_fn=_pullback_streamed,
            entry_poll_streamed=float(pcfg.get("entry_poll_streamed", 0.25)),
            position_fn=lambda o: (BOOK.info(find_key(o))
                                   if BOOK is not None else None),
            fill_wait_seconds=float(pcfg.get("fill_wait_seconds", 120)))
        apply_strategy_numbers()   # the popup's pullback window, if set (9/9)
    return _PULLBACK


# --- AN EDITED ALERT IS A REPLACEMENT, NOT A SECOND TRADE (9/14) -------------
# The evidence and the identity rules live in alert_revision.py; the DECISION
# is pure and tested there. The cancelling has to live here, because only the
# bridge holds the book and the pullback watcher.
_REVISIONS = alert_revision.Revisions()


def _edit_bid(p):
    """The current bid for a position we already hold, for FREE.

    Cache only: the quote bus is already watching this contract (we bought
    it), so reading its last sweep costs nothing of the 60/min option-snapshot
    budget and cannot make the edit wait on a network call. Falls back to the
    last bid the watchdog wrote on the record. Returns None when neither knows
    — and a None here means the edit is LOGGED ONLY, never guessed at.
    """
    try:
        occ = p.get("occ")
        qb = getattr(BOOK, "quotes", None) if BOOK is not None else None
        if occ and qb is not None:
            _ask, bid, _row = qb.get(occ)      # (ASK, BID, row) — ask first
            if bid:
                return float(bid)
    except Exception:                                   # noqa: BLE001
        pass
    try:
        bid = p.get("last_bid")
        return float(bid) if bid else None
    except (TypeError, ValueError):
        return None


def _edit_close(prior, p, why):
    """Close a position the caller's edit just proved was the wrong contract.

    Goes out through the EXISTING exit path — the same _place_impl CLOSE the
    pullback stock exit and the underlying hard stop use — so it inherits all
    of it: claim() pulls the resting stop and waits for the broker to let go
    before any sell leaves, the double-sell guard holds, a hand trade is
    refused, and the fill is confirmed before the trade is booked. No new sell
    routine exists for this, on purpose.
    """
    o = {"action": "CLOSE",
         "symbol": prior.get("symbol"),
         "side": prior.get("side"),
         "strike": prior.get("strike"),
         "expiry": prior.get("expiry"),
         "trader": prior.get("trader_name"),
         "kind": p.get("kind") or "option",
         "live": bool(p.get("live")),
         "raw": "edit replacement: " + str(why),
         "source": "edit"}
    with _DISPATCH_GATE:
        return _place_impl(o)


def _revise_filled(prior, order, key, sym, who, was, now):
    """THE EDIT EXCEPTION TO ENTRIES-ONLY (9/15, G: "if in profit keep the
    ratchet and set the stop to breakeven, if it's a losing trade, close it
    automatically").

    This is the ONE place the bot sells off something a room said, and it is
    not a room exit at all: the caller corrected the CONTRACT, which means the
    position we are holding is OUR misread of their call. Entries-only is
    about never following a caller's trims and stops — it was never about
    sitting in a contract they never asked for. Green, the trade is left
    running with its downside taken away; red, it is closed. A price-only edit
    never reaches here (the contract is unchanged, so it is not a revision at
    all), and neither does a different message id.
    """
    p = {}
    try:
        p = BOOK.info(key) or {}
    except Exception:                                   # noqa: BLE001
        p = {}
    try:
        fill = float(p.get("fill") or 0) or None
    except (TypeError, ValueError):
        fill = None
    bid = _edit_bid(p) if fill else None
    head = ("EDITED   %s — %s changed %s \u2192 %s, but the %s already filled "
            "at %s" % (sym, who, was, now, was,
                       ("%.2f" % fill) if fill else "its entry price"))

    # NO QUOTE, NO ACTION. Without a bid there is no way to know green from
    # red, and guessing would mean either selling a winner or leaving a loser
    # on a moved stop. Say so and leave it exactly as it was.
    if fill is None or bid is None:
        note(head + " — no live bid to judge it by, so it is LEFT ALONE; "
                    "position stays, ratchet owns it")
        return
    if (p.get("kind") or "option") != "option":
        note(head + " — not an option, so it is left alone; ratchet owns it")
        return

    if bid >= fill:
        ok = False
        try:
            ok = bool(BOOK.stop_to_breakeven(key))
        except Exception:                               # noqa: BLE001
            ok = False
        if ok:
            try:
                BOOK.mark_edit_breakeven(key)
            except Exception:                           # noqa: BLE001
                pass
            note(head + " and is green (bid %.2f) — stop moved to breakeven, "
                        "ratchet keeps it" % bid)
        else:
            # A swing on the caller's own stock level has no premium stop to
            # move; so does a position the broker refuses stops on. Left as it
            # is rather than pretending the downside is gone.
            note(head + " and is green (bid %.2f), but its stop could not be "
                        "moved to breakeven — left as it was, ratchet owns it"
                 % bid)
        return

    # RED: close it. Resolve-check first — this sells real money, so if the
    # order we are about to build does not land back on the very position we
    # measured, nothing goes out.
    _o_key = tkey({"trader": prior.get("trader_name"),
                   "symbol": prior.get("symbol"), "strike": prior.get("strike"),
                   "side": prior.get("side"), "expiry": prior.get("expiry")})
    if _o_key != key:
        note(head + " and is red (bid %.2f), but the exit order would not "
                    "resolve back to that exact position — nothing sold, "
                    "close it by hand if you want it out" % bid)
        return
    ok, msg = _edit_close(prior, p, "%s changed %s -> %s" % (who, was, now))
    if ok:
        note(head + " and is red (bid %.2f) — closed at market, wrong contract"
             % bid)
    else:
        note(head + " and is red (bid %.2f) — tried to close it and the broker "
                    "refused (%s); it is still open, ratchet owns it"
             % (bid, str(msg)[:90]))


def _revision_check(order):
    """An OPEN that revises one already pending stands the earlier one down.

    ENTRIES ONLY still holds (HANDOFF, EXITS): if the earlier contract has
    already FILLED, nothing is sold — the ratchet owns every exit — and the
    line says so out loud, so an edited alert can never leave a silent second
    position again.
    """
    try:
        priors = _REVISIONS.superseded_by(order)
    except Exception:                                   # noqa: BLE001
        return
    for prior in priors:
        try:
            _revise_one(prior, order)
        except Exception as _e:                         # noqa: BLE001
            note("EDITED   couldn't stand the earlier %s entry down (%s) — "
                 "check the popup's fills before the new one runs"
                 % (prior.get("symbol") or "?", str(_e)[:80]))


def _revise_one(prior, order):
    sym = prior.get("symbol") or str(order.get("symbol") or "?").upper()
    who = prior.get("trader_name") or "the caller"
    was = alert_revision.label(alert_revision.as_order(prior), order)
    now = alert_revision.label(order, alert_revision.as_order(prior))
    key = prior.get("key")
    state = None
    if BOOK is not None and key:
        try:
            state = BOOK.state_of(key)
        except Exception:                               # noqa: BLE001
            state = None
    if state == positions.FILLED:
        _revise_filled(prior, order, key, sym, who, was, now)
        _REVISIONS.drop(prior)
        return
    hunts = 0
    if _PULLBACK is not None:
        try:
            hunts = _PULLBACK.cancel_order(alert_revision.as_order(prior))
        except Exception:                               # noqa: BLE001
            hunts = 0
    pulled = False
    if BOOK is not None and key and state == positions.WORKING:
        try:
            BOOK.cancel_entry(key, "the caller edited the alert")
            pulled = True
        except Exception:                               # noqa: BLE001
            pulled = False
    if hunts and pulled:
        what = "the earlier pullback is cancelled and its resting bid pulled"
    elif hunts:
        what = "the earlier pullback is cancelled"
    elif pulled:
        what = "the earlier resting bid is cancelled"
    else:
        what = "the earlier entry had nothing left to cancel"
    note("EDITED   %s — %s changed %s \u2192 %s; %s, only the new one stands"
         % (sym, who, was, now, what))
    _REVISIONS.drop(prior)


def _alert_tape_register(order):
    """Put this alert's contract on the slow price recorder. Never raises.

    Only entries (OPEN/ADD) on OPTIONS: a CLOSE is about a contract that is
    already being taped by the fast bus, and futures have no OCC symbol.
    An order whose strike/expiry cannot be turned into a real contract is
    skipped rather than guessed at — a price filed under the wrong contract
    is worse than no price.
    """
    try:
        if order.get("action") not in ("OPEN", "ADD"):
            return
        if (order.get("kind") or "option") == "future":
            return
        rec = getattr(BOOK, "alert_tape", None) if BOOK is not None else None
        if rec is None:
            return
        from occ import build as _occ_b
        try:
            occ = _occ_b(order.get("symbol"), order.get("expiry"),
                         order.get("side"), order.get("strike"))
        except (ValueError, TypeError):
            try:
                # Execution resolves 0DTE and short dates later. The recorder
                # runs first, so resolve the same shorthand here or it loses
                # those alerts before the order path has normalized them.
                from webull_options import expiry_to_date as _expiry_date
                occ = _occ_b(order.get("symbol"),
                             _expiry_date(order.get("expiry")),
                             order.get("side"), order.get("strike"))
            except (ValueError, TypeError):
                note("ALERT-TAPE GAP %s — exact contract unavailable "
                     "(side=%s strike=%s expiry=%s)"
                     % (order.get("symbol") or "?", order.get("side"),
                        order.get("strike"), order.get("expiry")))
                return
        rec.register(occ, order)
    except Exception:                                   # noqa: BLE001
        pass        # recording is never allowed to touch the order path


_TREND_SEEN = {}
_TREND_HEAD = ("ts,date,time,coid,room,caller,symbol,side,strike,expiry,"
               "label,with_trend,reversal,last_highs,last_lows,legs\n")


def _alert_trend_log(order):
    """Write the stock's SWING STRUCTURE beside every option entry alert —
    alert_trend.csv (G, 9/17: "yes add alert label"). trend.py reads higher
    highs + higher lows (UP), the mirror (DOWN) or CHOP off the last 90
    one-minute bars. MEASUREMENT ONLY: it runs in its own thread after the
    order path has the order, costs one stock-bars request, is skipped for a
    symbol already labelled this minute (relays), and never raises. Nothing
    reads this file to decide a trade."""
    try:
        if order.get("action") not in ("OPEN", "ADD"):
            return
        if (order.get("kind") or "option") == "future":
            return
        sym = str(order.get("symbol") or "").upper()
        client = WB or WB_LIVE
        if not sym or client is None or not hasattr(client, "stock_minute_bars"):
            return
        minute = int(time.time() // 60)
        if _TREND_SEEN.get((sym, str(order.get("side")))) == minute:
            return
        _TREND_SEEN[(sym, str(order.get("side")))] = minute
        snap = dict(order)

        def _work():
            try:
                import trend as _trend
                now = time.time()
                stamp = time.localtime(now)
                today = time.strftime("%Y-%m-%d", stamp)
                # TODAY'S bars only: yesterday's afternoon glued to this
                # morning across the overnight gap is not a swing structure.
                bars = [b for b in client.stock_minute_bars(sym, 90)
                        if time.strftime("%Y-%m-%d",
                                         time.localtime(b[0])) == today]
                got = _trend.read(bars)
                if len(bars) < 15:
                    got["label"] = "EARLY"      # under 15 minutes of tape
                path = os.path.join(HERE, "alert_trend.csv")
                fresh = not os.path.exists(path)
                cells = [
                    "%.3f" % now, time.strftime("%Y-%m-%d", stamp),
                    time.strftime("%H:%M:%S", stamp), snap.get("coid") or "",
                    snap.get("room") or snap.get("channel") or "",
                    snap.get("trader") or "", sym, snap.get("side") or "",
                    snap.get("strike") or "", snap.get("expiry") or "",
                    got["label"], _trend.with_or_counter(got["label"],
                                                         snap.get("side")),
                    got["reversal"],
                    "/".join("%.2f" % v for v in got["highs"]),
                    "/".join("%.2f" % v for v in got["lows"]), got["legs"]]
                with open(path, "a", encoding="utf-8", newline="") as fh:
                    if fresh:
                        fh.write(_TREND_HEAD)
                    fh.write(",".join('"%s"' % str(c).replace('"', "'")
                                      if "," in str(c) else str(c)
                                      for c in cells) + "\n")
                note("TREND    %s %s — %s (%s) · %s"
                     % (sym, snap.get("side") or "", got["label"],
                        _trend.with_or_counter(got["label"], snap.get("side")),
                        got["legs"] or "not enough bars yet"))
            except Exception:                           # noqa: BLE001
                pass
        threading.Thread(target=_work, name="trend:%s" % sym,
                         daemon=True).start()
    except Exception:                                   # noqa: BLE001
        pass        # a label is never allowed to touch the order path


def process_order(order):
    """Every gate an order passes between "the reader decided" and place().

    Extracted from Handler.do_POST (12/6, gateway trial) so the extension's
    order posts and the gateway intake run the IDENTICAL gauntlet — entries-
    only, expiry resolution, listed-contract verification, ticker check,
    micros, bare-exit resolution, stale-expiry refusal, the edit check —
    with no second copy to drift. Returns (http_status, message); the HTTP
    handler replies with it, the gateway intake records it.

    The STOP file is checked here as well as in do_POST: do_POST checks it
    before parsing the body (its 423 predates the order), and this copy is
    what stops a gateway order when STOP lands mid-trial. _place_impl checks
    it a third time at the broker door. Same rule, every door.
    """
    if _stop_file_set():
        note("BLOCKED  the STOP file is here, so nothing goes out")
        return (423, "the STOP file is in the folder — nothing fires")
    sym = str(order.get("symbol", "")).upper()
    if not sym:
        return (400, "no symbol in that order")
    # ENTRIES ONLY (9/3, his word: "we only follow entries and let our
    # ratchet do its thing. Remove anything we have on trims and close").
    # A room's TRIM / CLOSE / STOPMOVE never sells here — the ratchet's
    # stop at the broker is the only exit. The extension has the same
    # gate; this copy is the backstop for a stale extension or any other
    # poster. The bridge's OWN exits carry a "source" (pullback stock
    # stop, underlying hard stop) and never touch do_POST, so they are
    # untouched. 9/3 10:35: Ari trimmed WMT 108C, the bot's 1-lot sold
    # out while he stayed in — that is the line this closes. Written to
    # trades.log WITH the room's text, so the next "why did it exit?"
    # has its answer. settings.json execution.exit_policy:"full" is
    # the one-line way back to obeying room exits.
    # 9/3 11:45 autopilot: the extension stamps EVERY order
    # source:"discord-extension", so `not order.get("source")` never
    # matched and this backstop was dead — the 11:00 "CLOSE NVDA" walked
    # straight past it to the strike/expiry check. Only the bridge's OWN
    # exit sources are exempt; a room poster of any name is gated.
    if order.get("action") in ("TRIM", "CLOSE", "STOPMOVE") \
            and str(order.get("source") or "") not in ("pullback", "under-stop"):
        _xp = str((EXEC.get("exit_policy") or CFG.get("exit_policy")
                   or "entries_only")).lower()
        if _xp != "full":
            note("EXIT-IGNORED %s %s — entries only: the ratchet owns "
                 "the exit (%s said: %s)"
                 % (order.get("action"), sym,
                    str(order.get("trader") or "the room")[:30],
                    str(order.get("raw") or "")[:100].replace("\n", " ")))
            return (400,
                "entries only — %s's %s on %s was noted, not traded; the "
                "ratchet stop is the exit" %
                (str(order.get("trader") or "the room")[:30],
                 str(order.get("action")).lower(), sym))
    # "BTO MNQ1 29115 quickie" — that room writes the CONTRACT COUNT onto
    # the root, so the symbol lands here as "MNQ1": not a futures root, not
    # a real ticker either, so it matched no gate below and the call was
    # dropped without a single line in trades.log (8/18 22:42 and 8/25
    # 21:38, both silent). Same shape as the bare-futures-exit and
    # micros-only fixes further down: a known root with a small count (or a
    # TradingView "!") stuck on the end IS that root. Only ever rewrites a
    # symbol that is NOT already a root, so ES/NQ/NG/SI are untouched.
    if sym not in FUT_MULT:
        _bare = sym.rstrip("!")
        _root = _bare.rstrip("0123456789")
        if (_root != _bare and _root in FUT_MULT
                and len(_bare) - len(_root) <= 2):
            note("FUTURES  %s -> %s (that's the contract count stuck on "
                 "the root, not a ticker)" % (sym, _root))
            sym = _root
            order["symbol"] = sym
    # No ticker is ever blocked — the allowed-list filter is deleted, on
    # his word: "no filters wanted." The one check left isn't a filter:
    # a futures root has to be in the multiplier table, because without
    # its multiplier the money math would be fiction.
    if order.get("kind") == "future" and sym not in FUT_MULT:
        note("BLOCKED  %s isn't a futures contract I know the "
             "multiplier for" % sym)
        return (403, "%s isn't a futures product I know — "
                                "not sent" % sym)

    cap = (HARD_MAX_SELL_QTY
           if order.get("action") in ("CLOSE", "TRIM")
           else (HARD_MAX_QTY if order.get("live") else HARD_MAX_QTY_DRY))
    try:
        qty = max(1, min(int(order.get("qty") or 1), cap))
    except (TypeError, ValueError):
        qty = 1
    order["qty"] = qty

    # A broker needs the exact contract. The room's "all out of AMD" doesn't
    # have one, so the extension fills it in from what you're holding — if
    # it arrives here empty, something upstream lost track and the right
    # answer is to send nothing.
    # "in SPY 747C @ 3.00" — a real entry with no date on it. The room's own
    # rules message says contracts are weekly unless they spell out 0DTE or
    # a date, so the date isn't missing, it's implied. Filled in here rather
    # than in the parser so there's exactly one copy of the calendar, and
    # only ever for an entry that already named a strike — a close still
    # gets its contract from the position you're holding, never from a
    # guess. Set assume_weekly_expiry to false in settings.json to turn this
    # off and have those calls refused instead.
    # READ THE CLUES BEFORE GUESSING (9/7). The old code jumped straight
    # to "this week's Friday" for anything with no date. Looking at the
    # 27 real dateless alerts in the journal, **26 of them contained a
    # clue the caller actually gave** and the blanket Friday overrode it:
    #
    #   "SPCX | $143 C 4.75 MAY SWING"   -> Friday. Wrong by MONTHS.
    #   "TSLA | $352.5 C 7.36 NEXT WEK"  -> Friday. Wrong by a WEEK.
    #
    # The parser already reads 0dte / 4dte / an OSI symbol / futures.
    # These two it does not, so they are read here from the raw message.
    # This is context, not guessing: the caller said it, we just were
    # not listening.
    if (order.get("action") in ("OPEN", "ADD") and order.get("strike")
            and not order.get("expiry")):
        _got = _expiry_from_clues(order)
        if _got:
            order["expiry"], _why = _got
            note("no explicit date, but the call said %s -> %s"
                 % (_why, order["expiry"]))
            order["_expiry_guessed"] = True

    # NOTHING IN THE MESSAGE — so ASK THE LISTING, don't assume it.
    #
    # The rule is one line (G, 9/10): "if it doesn't have a date, it
    # defaults to zero DTE." What the old code did instead was split by
    # ticker — same-day for a short hard-coded list of ETFs and indices,
    # "a single stock has FRIDAY WEEKLIES ONLY" for everything else — and
    # that second half was simply stale. 9/14 proved it twice inside two
    # minutes: the dateless TSLA 357.5c the room priced at $1.42 (that
    # day's 0DTE) was bought as the 9/18 weekly at $7.40, and the very
    # next entry was an NVDA 210P expiring WEDNESDAY 9/16 — a midweek
    # expiry on a single stock, which the assumption said cannot exist.
    #
    # So nothing is assumed now. One batched snapshot call asks Webull
    # which of the plausible dates it actually lists for this exact
    # contract; today wins if today is listed, otherwise the nearest date
    # that is. The static table is kept for one job only — the answer when
    # that lookup cannot answer — and the log says when it was used.
    if (order.get("action") in ("OPEN", "ADD") and order.get("strike")
            and not order.get("expiry")
            and EXEC.get("assume_weekly_expiry", True)):
        try:
            _exp, _why, _asks = _dateless_expiry(sym, order)
        except Exception:                           # noqa: BLE001
            _exp = _why = None
            _asks = {}
        if _exp:
            order["expiry"] = _exp
            note("EXPIRY   %s %s%s had no date — using %s: %s"
                 % (sym, order.get("strike"),
                    str(order.get("side") or "")[:1].upper(), _exp, _why))
            # And the caller's own premium is the check on that answer.
            order["_expiry_guessed"] = True
            if _asks:
                order["_expiry_verified"] = True
            _bad = _price_sanity(sym, order, _asks)
            if _bad:
                note(_bad)
                return (403, _bad)

    # AND THE CONTRACT ITSELF HAS TO EXIST (9/15). Everything above settles
    # WHICH date; this asks the broker whether that date is real. It is the
    # same question the dateless path already asks, now asked of the dates
    # the caller typed out too — see _verify_listed for why a table of
    # which names have Mon/Wed expirations cannot be trusted to stay true.
    _nope = _verify_listed(sym, order)
    if _nope:
        note(_nope)
        return (403, _nope)

    # IS THAT A TICKER, OR A WORD FROM THE MESSAGE? (9/8)
    # The reader treats a capitalised word in front of a strike as a
    # ticker. Almost always right; occasionally catastrophic:
    #   "...then can go with 773c."          -> OPEN WITH 773C, at market
    #   "| EXIT ALERT Ticker: NBIS Stopped"  -> CLOSE EXIT (real one: NBIS)
    # Blocking words one at a time never converges — blocking VERY moved
    # the misread to GREEN, and "PROFITS FROM JUNE" produced ticker JUNE.
    # So: extension/optionable.txt, 6,337 option roots pulled from the
    # broker's own universe. If they do not list options on it, we do not
    # send it. Checked against every symbol our alerts have ever produced:
    # the 33 it blocks are all words or delisted small caps, zero real
    # alerts. Fails OPEN and says so if the file is missing or short — a
    # data file that failed to load must never become a silent trading halt.
    # Rebuild: python3 refresh_optionable.py
    try:
        import symbols as _syms
        _sok, _swhy = _syms.check(sym)
        if not _sok:
            note("NOT-A-TICKER %s — %s (%s said: %s)"
                 % (sym, _swhy,
                    str(order.get("trader") or "the room")[:30],
                    str(order.get("raw") or "")[:90].replace("\n", " ")))
            return (400, _swhy)
    except Exception:
        pass          # the guard itself must never stop a trade

    # NO DATE, NO TRADE (9/7). G's rule: nothing assumed, nothing guessed
    # — every number the machine acts on has to be real, polled or pulled.
    # The weekly-expiry fill-in above is the one place a GUESS reached a
    # real order: it fired 75 times and 18 of those became live trades.
    # With `assume_weekly_expiry` off it no longer fires, and this says so
    # in one clear sentence instead of letting the order die further down
    # with an unreadable broker error. Refusing costs a missed trade;
    # guessing buys a contract nobody named. Turn it back on in
    # settings.json (execution.assume_weekly_expiry = true) if a room's
    # rules genuinely make the date implied.
    if (order.get("action") in ("OPEN", "ADD")
            and (order.get("kind") or "option") == "option"
            and order.get("strike") and not order.get("expiry")):
        _nd = ("%s %s%s has NO EXPIRY in the call and guessing one is off "
               "— nothing was sent. Post the date, or set "
               "execution.assume_weekly_expiry back to true."
               % (sym, order.get("strike"), order.get("side") or ""))
        note("NO-DATE  " + _nd)
        # process_order answers with a (status, msg) pair — the HTTP
        # handler turns it into the reply, so a refusal here still reaches
        # the extension as a real HTTP response. No response at all would
        # look exactly like a dead bridge and trigger a retry. 403 is the
        # same shape the futures-multiplier refusal above uses.
        return (403, _nd)

    # A bare futures exit ("close MGC") reaches here without its kind tag —
    # the reader marks entries, not one-word exits — and the option gate
    # below then demanded a strike/expiry a future never has. That block
    # stranded a NAKED NinjaTrader MGC long on 8/21 (and MES/NFLX/MGC
    # closes before it). A known futures root with no strike IS a future.
    if not order.get("kind") and order.get("strike") is None \
            and str(order.get("symbol") or "").upper() in (
                "ES", "NQ", "MES", "MNQ", "NES", "NNQ", "YM", "MYM", "RTY",
                "M2K", "CL", "MCL", "GC", "MGC"):
        order["kind"] = "future"
    # NANOS ONLY, ALWAYS (Gian, 2026-12-07; was micros-only 8/23): a room's
    # "NQ", "ES", "MNQ" or "MES" is executed as the nano — NNQ, NES — on
    # every leg and for every action. Full-size NQ is $20/pt against the
    # nano's $0.20; one unmapped symbol would be a 100x position.
    if order.get("kind") == "future":
        _MICRO = {"NQ": "NNQ", "MNQ": "NNQ", "ES": "NES", "MES": "NES",
                  "YM": "MYM", "RTY": "M2K", "GC": "MGC", "CL": "MCL"}
        _fs = str(order.get("symbol") or "").upper()
        if _fs in _MICRO:
            order["symbol"] = _MICRO[_fs]
            note("FUTURES  %s -> %s (smallest size, always)"
                 % (_fs, order["symbol"]))

    # A micro and its full-size root are ONE position. Stormzy's "ALL OUT
    # ES" (8/21 11:36) arrived on a live MES long, found no "ES" in the
    # book, and webull_futures answered "you're not in ES" without writing
    # a single line — a SILENT drop, and the position stayed open. The
    # extension rewrites this too; the same rule lives here so a stale
    # extension can never lose an exit. Deliberately narrow: exits only,
    # no strike, and only when the book holds the micro and NOT the plain
    # root — so an equity sharing a futures root (CL, SI, GC) is never
    # touched. Rewrites the SYMBOL, not just the key: webull_futures picks
    # its contract off order["symbol"], so a key-only fix would have sold
    # a full-size ES against a micro long.
    if order.get("action") in ("CLOSE", "TRIM") \
            and order.get("strike") is None and BOOK is not None:
        _sib = FUT_MICRO_OF.get(sym)
        try:
            _need = bool(_sib) and not BOOK.find_by_symbol(sym) \
                and bool(BOOK.find_by_symbol(_sib))
        except Exception:                           # noqa: BLE001
            _need = False
        if _need:
            note("FUTURES  %s exit routed to your %s position — the micro "
                 "and its full-size root are one trade" % (sym, _sib))
            order["symbol"] = _sib
            order["kind"] = "future"
            sym = _sib

    if order.get("live") and order.get("action") != "TRIM" \
            and order.get("kind") != "future" \
            and not (order.get("strike") and order.get("expiry")):
        # 8/24: Bullwinkle's bare "OUT NVDA 4.25" landed here and got
        # BLOCKED while both accounts sat in his NVDA 207.5C — the book
        # KNEW the contract; the gate never asked it. A bare exit now
        # resolves against the book: the trader's own position in that
        # ticker first, else the only position in it. Two different
        # contracts held with no owner match still block — guessing which
        # to sell is worse than asking.
        _cands = []
        if BOOK is not None:
            try:
                # rooms=True: his hand trades are not candidates (9/2)
                _cands = [(k, BOOK.info(k))
                          for k in BOOK.find_by_symbol(sym, rooms=True)]
                _cands = [(k, p) for k, p in _cands if p]
                _who = str(order.get("trader") or "").strip().lower()
                if _who and len(_cands) > 1:
                    _own = [(k, p) for k, p in _cands
                            if _who in str(p.get("who") or k).lower()]
                    if _own:
                        _cands = _own
            except Exception:                       # noqa: BLE001
                _cands = []
        if len(_cands) == 1:
            _k, _p = _cands[0]
            order["strike"] = _p.get("strike")
            order["expiry"] = _p.get("expiry")
            if not order.get("side"):
                order["side"] = _p.get("side")
            note("RESOLVED %s %s — bare exit matched to your held %s %s%s "
                 "%s" % (order.get("action"), sym, sym,
                         order.get("strike"),
                         "C" if str(order.get("side") or "").upper().startswith("CALL") else "P",
                         order.get("expiry") or ""))
        else:
            note("BLOCKED  %s %s arrived with no strike/expiry%s" %
                 (order.get("action"), sym,
                  " (you hold %d different %s contracts — say which)"
                  % (len(_cands), sym) if len(_cands) > 1 else ""))
            return (400,
                "that order didn't say which contract (no strike or expiry), so "
                "nothing was sent. Close it in the Webull app if you're in it.")

    # An expiry in the recent past is never a real call — it's a stale
    # repost, a scrape of an old message, or a typo. On Aug 3 a July 31
    # contract got bought three days dead in the dry run. Recent-past
    # only: "1/15" posted in August correctly means NEXT January (the
    # rooms trade LEAPs), so a date more than 60 days gone rolls forward
    # instead of refusing. One copy of this calendar, here, so every
    # source that can reach the bridge — extension, replay, anything —
    # goes through it in dry run and real alike.
    if order.get("action") in ("OPEN", "ADD") and order.get("expiry") \
            and order.get("kind") != "future":
        stale = _expiry_recently_past(order.get("expiry"))
        if stale:
            note("BLOCKED  %s %s %s — expiry %s already passed (%s)" %
                 (order.get("action"), sym, order.get("strike"),
                  order.get("expiry"), stale))
        if stale:
            return (400,
                "that contract's expiry (%s) %s — an expired option can't "
                "be opened, so nothing was sent. If this was a fresh call, "
                "the date was a typo; take it by hand if you mean it."
                % (order.get("expiry"), stale))

    # THE EDIT CHECK, LAST (9/14). It runs here and not earlier because
    # the contract is only final now: the dateless-expiry lookup, the
    # micros rewrite and the bare-exit resolver have all had their say, so
    # "did the caller change the contract?" is asked of the same fields the
    # broker is about to be given.
    _revision_check(order)
    ok, msg = place(order)
    if ok and order.get("action") == "OPEN":
        try:
            _REVISIONS.record(order, tkey(order))
        except Exception:                           # noqa: BLE001
            pass
    return (200 if ok else 502, msg)


# ===== GATEWAY TRIAL (12/6) — a second pair of ears, one book =================
# Gian's call: trial a Discord Gateway reader on a DUMMY account for ~1 week,
# LIVE, against the extension. Both paths run the whole time; this section is
# the arbitration that makes that safe:
#
#   * ONE dedup registry keyed by Discord message id (+ normalized text hash,
#     so an EDIT is a revision, not a duplicate). The extension's order posts
#     already carry msg.mid; the gateway posts the same id. First arrival to
#     reach an order claims the slot; the second is logged and dropped.
#     Double-trading is therefore structurally impossible, and failover needs
#     no mode flip: if the gateway dies, extension posts simply start
#     winning the claim again.
#   * The gateway intake parses with the PRODUCTION parser (jsparse → node
#     parser.js), falls to the same AI lane on a miss, applies the same
#     server-checkable gates (3-minute stale refusal, 0.6 confidence hold,
#     rooms.txt on/off, backfill suppression, reply refusal, read-only
#     rooms, AI verify), resolves the two-message shapes against the BOOK,
#     and fires through process_order() — the identical gauntlet the
#     extension's posts pass. There is no parallel order path.
#   * Every arrival from both paths is appended to
#     gateway_trial/path_compare.jsonl; compare_paths.py turns that into the
#     latency/miss/failover verdict at week's end.
#   * Kill switch: settings.json gateway_reader.enabled (default false),
#     re-read on every intake, so the flip is instant. Env
#     GATEWAY_READER_ENABLED=1/0 overrides when set.
#
# What the gateway path deliberately does NOT replicate (extension-only
# state, noted in the trial report): the voice-copy suppression (voice has
# no message id and stays extension-only), the popup's per-room LIVE/TESTING
# toggles (chrome storage — the bridge mirrors the live flag it last saw
# the extension use for that room, with settings overrides), and
# channel_disabled server switches (rooms.txt state is the bridge's truth).

import hashlib as _gw_hashlib

_GW_LOCK = threading.Lock()
_GW_SEEN = {}          # (mid, text_hash) -> (claimed_at, path)
_GW_SEEN_TTL = 600     # 10 minutes — an edit inside the window still passes
_GW_SEEN_MAX = 5000
_GW_ECHOES = {}        # (who, sym, side, strike, expiry, limit, day) -> ts
_GW_LOADED = {}        # who -> {symbol, side, strike, expiry, ts, used}
_GW_LASTCALL = {}      # (who, sym) -> {side, strike, expiry, limit, ts}
_GW_ROOM_LIVE_OBS = {}  # room label -> (live, ts) as last posted by extension
_GW_STATE = {"last_heartbeat": 0.0, "connected": False, "connected_at": 0.0,
             "outage": False, "ever": False}
_GW_CFG_CACHE = {"mtime": None, "cfg": {}}
_GW_ROOMS_CACHE = {"mtime": None, "rooms": []}
_GW_COMPARE = os.path.join(HERE, "gateway_trial", "path_compare.jsonl")
_GW_VOCAB = ["SPY", "QQQ", "IWM", "DIA", "AAPL", "AMD", "NVDA", "NFLX",
             "TSLA", "META", "MSFT", "AMZN", "GOOGL", "GOOG", "PLTR",
             "COIN", "HOOD", "SMCI", "AVGO", "MU", "INTC", "BABA", "UBER",
             "SNOW", "CRM", "ORCL", "BAC", "XOM"]
_GW_BOKA_IDS = {"1288291150083653652", "1499190814482632825",
                "1395159239164432515", "1387459050505240597"}
_GW_VERO_IDS = {"1323708708374450247", "760694103401955378",
                "1095502893559316482"}
_GW_FUT_SIBLINGS = [("NQ", "MNQ"), ("ES", "MES"), ("YM", "MYM"),
                    ("RTY", "M2K"), ("CL", "MCL"), ("GC", "MGC")]
_GW_STALE_S = 180.0
_GW_CONF_HOLD = 0.6


def _gw_cfg():
    """settings.json's gateway_reader block, re-read when the file changes.

    The kill switch has to bite the moment Gian flips it, not at the next
    bridge restart — a switch that needs a restart is a switch he will
    discover is stale at 9:31 with real money moving."""
    path = os.path.join(HERE, "settings.json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return {}
    if _GW_CFG_CACHE["mtime"] != mtime:
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            block = data.get("gateway_reader") or {}
            _GW_CFG_CACHE["cfg"] = block if isinstance(block, dict) else {}
        except Exception:                               # noqa: BLE001
            _GW_CFG_CACHE["cfg"] = {}
        _GW_CFG_CACHE["mtime"] = mtime
    return _GW_CFG_CACHE["cfg"]


def _gw_enabled():
    env = os.environ.get("GATEWAY_READER_ENABLED")
    if env is not None and str(env).strip() != "":
        return str(env).strip().lower() in ("1", "true", "yes", "on")
    return bool(_gw_cfg().get("enabled"))


def _gw_norm_text(text):
    """The dedup identity of a message's words, path-independent.

    The extension's text is DOM-rendered (markdown gone, mentions shown as
    names); the gateway's is flattened from the API payload (markdown
    stripped reader-side, mentions approximated). Hashing either raw would
    make the SAME message look like two different ones and defeat the
    registry — the one failure this whole design exists to prevent. So both
    sides are normalized the same way here: case folded, markdown markers
    dropped, every @mention collapsed to one token, whitespace collapsed.
    Digits and letters survive untouched, so an edit that changes a strike,
    side or price still changes the hash and passes as a revision."""
    t = str(text or "").lower()
    t = re.sub(r"<@[!&]?\d+>", "@x", t)
    t = re.sub(r"@[\w.\-]+", "@x", t)
    t = re.sub(r"<#\d+>", "#x", t)
    t = re.sub(r"<a?:(\w+):\d+>", r":\1:", t)
    t = t.replace("**", "").replace("__", "").replace("~~", "")
    t = t.replace("`", "").replace(">", " ")
    return re.sub(r"\s+", " ", t).strip()


def _gw_text_hash(text):
    return _gw_hashlib.sha256(
        _gw_norm_text(text).encode("utf-8", "replace")).hexdigest()


def _gw_prune_locked(now):
    for k in [k for k, v in list(_GW_SEEN.items())
              if now - v[0] > _GW_SEEN_TTL]:
        _GW_SEEN.pop(k, None)
    while len(_GW_SEEN) > _GW_SEEN_MAX:
        oldest = min(_GW_SEEN, key=lambda k: _GW_SEEN[k][0])
        _GW_SEEN.pop(oldest, None)
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    for k in [k for k in list(_GW_ECHOES) if k[-1] != day]:
        _GW_ECHOES.pop(k, None)


def _gw_claim(mid, text, path, sibling=False):
    """Claim (mid, text) for one path. True = this arrival processes.

    Sibling legs (the second contract of a two-strike call) always pass:
    they share the message id with leg one by design and are a second
    trade, not a duplicate. They still record, so the registry knows the
    message was handled."""
    mid = str(mid or "")
    if not mid:
        return True     # no id (voice) — outside the registry entirely
    key = (mid, _gw_text_hash(text))
    now = time.time()
    with _GW_LOCK:
        _gw_prune_locked(now)
        prior = _GW_SEEN.get(key)
        if prior is not None and not sibling:
            return False
        if prior is None:
            _GW_SEEN[key] = (now, path)
        return True


def _gw_echo_key(sig, who):
    return (caller_key(who), str(sig.get("symbol") or "").upper(),
            str(sig.get("side") or ""), str(sig.get("strike")),
            str(sig.get("expiry") or ""), str(sig.get("limit")),
            time.strftime("%Y-%m-%d"))


def _gw_echo_seen(sig, who):
    """The extension guardCheck echo guard, server-side: the same contract
    at the same price from the same caller already ran today — a relay
    copy or a repost, not a second trade. Only with a posted price, exactly
    as guardCheck has it (priceless re-entries can't be told apart)."""
    if sig.get("action") != "OPEN" or sig.get("limit") is None:
        return False
    with _GW_LOCK:
        _gw_prune_locked(time.time())
        return _gw_echo_key(sig, who) in _GW_ECHOES


def _gw_echo_record(sig, who):
    if sig.get("action") != "OPEN" or sig.get("limit") is None:
        return
    with _GW_LOCK:
        _GW_ECHOES[_gw_echo_key(sig, who)] = time.time()


def _gw_note_lastcall(trader, symbol, side, strike, expiry, limit):
    if not symbol:
        return
    with _GW_LOCK:
        _GW_LASTCALL[(caller_key(trader), str(symbol).upper())] = {
            "side": side, "strike": strike, "expiry": expiry,
            "limit": limit, "ts": time.time()}


def _gw_record_arrival(mid, path, discord_ts, arrived_at, event, outcome,
                       channel_id="", room="", received_at=None):
    """One path_compare.jsonl line per arrival, both paths. Best-effort:
    the comparison record must never touch the trading path."""
    try:
        def _epoch(v):
            try:
                v = float(v)
            except (TypeError, ValueError):
                return None
            return v / 1000.0 if v > 1e12 else v
        row = {"mid": str(mid or ""), "path": path,
               "channel_id": str(channel_id or ""), "room": str(room or ""),
               "event": event or "create",
               "discord_ts": _epoch(discord_ts),
               "arrived_at": _epoch(arrived_at),
               "received_at": _epoch(received_at),
               "outcome": outcome}
        os.makedirs(os.path.dirname(_GW_COMPARE), exist_ok=True)
        with _GW_LOCK:
            with open(_GW_COMPARE, "a", encoding="utf-8") as f:
                f.write(json.dumps(row) + "\n")
    except Exception:                                   # noqa: BLE001
        pass


def _gw_extension_claim(order):
    """An extension order post claims its message id. Returns (won, arrived).

    Also learns two things the gateway intake needs and cannot see any
    other way: the room's LIVE/TESTING flag as the extension last used it
    (the toggles live in chrome storage), and the echo/last-call memory
    that keeps a later gateway copy of the same call from firing."""
    arrived = time.time()
    try:
        room_label = str(order.get("room") or "")
        if room_label:
            with _GW_LOCK:
                _GW_ROOM_LIVE_OBS[room_label] = (bool(order.get("live")),
                                                 arrived)
        mid = str(order.get("message_id") or "")
        if not mid:
            return True, arrived
        won = _gw_claim(mid, order.get("raw") or "", "extension",
                        sibling=bool(order.get("sibling")))
        if won and order.get("action") in ("OPEN", "ADD"):
            _gw_echo_record(order, order.get("trader"))
            _gw_note_lastcall(order.get("trader"), order.get("symbol"),
                              order.get("side"), order.get("strike"),
                              order.get("expiry"), order.get("limit"))
        return won, arrived
    except Exception:                                   # noqa: BLE001
        return True, arrived    # dedup must never eat a real order by error


def _gw_rooms():
    try:
        mtime = os.path.getmtime(ROOMS_TXT)
    except OSError:
        return []
    if _GW_ROOMS_CACHE["mtime"] != mtime:
        try:
            _GW_ROOMS_CACHE["rooms"] = read_rooms()
        except Exception:                               # noqa: BLE001
            _GW_ROOMS_CACHE["rooms"] = []
        _GW_ROOMS_CACHE["mtime"] = mtime
    return _GW_ROOMS_CACHE["rooms"]


def _gw_room_by_id(channel_id):
    for r in _gw_rooms():
        if str(r.get("id")) == str(channel_id):
            return r
    return None


def _gw_room_live(room):
    """Real money or paper for a gateway order in this room.

    The popup's per-room toggles live in chrome storage; the bridge never
    sees them directly. Order of truth: an explicit settings list wins
    (gateway_reader.testing_channels / live_channels), then the live flag
    the extension last posted an order with for this room (learned in
    _gw_extension_claim, good for 24h), then the extension's own default —
    live unless flipped (BORN_TESTING is empty, the 9/8 sweep cleared every
    test flag). The trial plan tells Gian: flip a room to TESTING in the
    popup and add it to testing_channels too, or the gateway keeps firing
    it live while the extension papers it."""
    cfg = _gw_cfg()
    cid = str(room.get("id") or "")
    testing = [str(x) for x in (cfg.get("testing_channels") or [])]
    if cid in testing:
        return False
    live_list = [str(x) for x in (cfg.get("live_channels") or [])]
    if live_list:
        return cid in live_list
    with _GW_LOCK:
        obs = _GW_ROOM_LIVE_OBS.get(str(room.get("label") or ""))
    if obs and time.time() - obs[1] < 86400:
        return bool(obs[0])
    return True


def _gw_relay_unwrap(channel_id, author, text):
    """The extension's relay unwrap, ported line for line (background.js
    8/30 + 9/2 + 9/9): one bot account relays every trader; re-book the
    call under the REAL trader or per-trader claims and the scoreboard
    break. Returns (author, cfg_tweaks)."""
    tweaks = {}
    author = str(author or "?")
    text = str(text or "")
    if re.match(r"^(ztradez\s*bot|hd\s*greeter)", author, re.I):
        m = re.match(r"\s*(?:the\s+)?([A-Za-z][\w .\-]{1,24}?)[’']s\b", text) \
            or re.search(r"\b([A-Z][\w .\-]{1,24}?)[’']s\s+"
                         r"(?:ideas|alerts|trades|plays|calls|entries)\b",
                         text[:140], re.I)
        if m:
            author = m.group(1).strip()
        else:
            fm = re.search(r"#\s*[^\w#]*([a-z0-9][a-z0-9\-]{1,40})\s*•\s*"
                           r"\d{1,2}:\d{2}\s*[AP]M\s*$", text, re.I) \
                or re.search(r"#\s*[^\w#]*([a-z0-9][a-z0-9\-]{1,40})\s*•\s*"
                             r"\d{1,2}:\d{2}\s*[AP]M", text, re.I)
            if fm:
                slug = fm.group(1).lower()
                names = {
                    "market-bishop": "The Market Bishop",
                    "mr-top-hat": "MR.TOPHAT", "jpm-investments": "Jpm Options",
                    "king-maker": "King Maker", "adex-swings": "Adex",
                    "sir-goldman": "Sir Goldman", "are-swings": "are-alerts",
                    "are-alerts": "are-alerts", "guru-futures": "Market Guru",
                    "cranmer": "Cranmer", "madhatter-trades": "MadHatter",
                    "clutchinvestments": "Clutch",
                    "namrood-options": "Namrood", "demon": "Demon",
                    "eva-panda": "EvaPanda", "evapanda": "EvaPanda",
                    "kumo": "KuMo", "stormzy": "Stormzy",
                    "nitro-trades": "Nitro Trades",
                    "stockguy007": "stockguy007", "bullwinkle": "Bullwinkle",
                    "top-flow": "Top Flow", "scalps": "ZT scalps",
                }
                author = names.get(slug, slug)
    if str(channel_id) == "1449226651064991806":
        m = re.search(r"from\s*[^\w]*([a-z0-9][a-z0-9\-]{1,30})", text, re.I)
        if m:
            slug = m.group(1).lower()
            owls = {"shabs-sky-alerts": "shabs", "shabs": "shabs",
                    "eli-alerts": "eli", "eli": "eli",
                    "muggzone-options": "MuggZone",
                    "giul-heatseeker": "Giul", "florida-man": "Florida Man",
                    "common-stock": "Common Stock",
                    "jon-and-kian": "Jon and Kian", "ab": "AbTrades",
                    "tt": "TT", "eva": "Eva", "neal": "Neal"}
            author = owls.get(slug, slug)
            if author == "MuggZone":
                tweaks["entry_no_verb"] = True
            if author in ("shabs", "eli"):
                tweaks["default_symbol"] = "SPX"
    return author, tweaks


def _gw_parse_cfg(room, author, text):
    """The parser config the extension would build for this room/message.

    Mirrors background.js cfg() + the per-message tweaks: allowed_symbols
    vocabulary, dot_date / pivot_root / read_only / default_symbol /
    entry_no_verb from the rooms.txt-derived CFG lists, Boka's bare-percent
    and adding-is-entry dialect, index_broker, extra veto words — then the
    relay unwrap's author tweaks on top."""
    cid = str(room.get("id") or "")
    allowed = sorted(set(
        [str(x).upper() for x in (CFG.get("allowed_symbols") or [])]
        + _GW_VOCAB))
    cfg = {"allowed_symbols": allowed,
           "extra_veto_words": CFG.get("extra_veto_words") or [],
           "index_broker": EXEC.get("index_broker"),
           "dot_date": cid in [str(x) for x in
                               (CFG.get("dot_date_channels") or [])],
           "pivot_root": (CFG.get("pivot_channels") or {}).get(cid),
           "read_only": cid in [str(x) for x in
                                (CFG.get("read_only_channels") or [])],
           "entry_no_verb": cid in [str(x) for x in
                                    (CFG.get("entry_no_verb_channels")
                                     or [])]}
    ds = (CFG.get("default_symbol_channels") or {}).get(cid)
    if ds:
        cfg["default_symbol"] = str(ds).upper()
    if cid in _GW_BOKA_IDS:
        cfg["bare_pct_trims"] = False
        cfg["adding_is_entry"] = True
    author, tweaks = _gw_relay_unwrap(cid, author, text)
    cfg.update(tweaks)
    return cfg, author


class _GwParseUnavailable(Exception):
    pass


def _gw_parse(text, cfg):
    """The production parser, server-side. Raises _GwParseUnavailable when
    node cannot answer — the intake then stands down and the extension
    carries the message, which is the correct failure direction."""
    try:
        import jsparse
        out = jsparse.parse_many([text], [cfg])
    except Exception as e:                              # noqa: BLE001
        raise _GwParseUnavailable(str(e)[:160])
    sig = dict(out[0]) if out else {}
    sig["raw"] = text
    return sig


def _gw_looks_trade_like(t):
    t = str(t or "")
    if not t or len(t) > 400:
        return False
    if not re.search(r"\d", t):
        return False
    if not re.search(r"(^|[^A-Za-z])\$?[A-Za-z]{1,5}([^A-Za-z]|$)", t):
        return False
    return bool(re.search(
        r"\b(in|out|sold|sell|selling|buy|bought|bto|stc|trim(?:med|ming)?|"
        r"clos(?:e|ed|ing)|long|short|calls?|puts?|add(?:ed|ing)?|stopped|"
        r"filled|entry|exit|took|target|tp|sl)\b", t, re.I))


def _gw_same_underlying(a, b):
    a = str(a or "").upper().strip()
    b = str(b or "").upper().strip()
    if a == b:
        return True
    return any((a in pair and b in pair) for pair in _GW_FUT_SIBLINGS)


# S1 (12/6 latency audit): /read text cache, key (text, allowed-set),
# TTL 60s, mirroring _IMG_SEEN. The same alert text relayed by two
# rooms — or re-read by aiVerify seconds after the AI lane read it —
# used to pay a second full LLM round trip (0.5–3s typical, up to the
# whole provider budget worst-case) for a byte-identical question.
# Cached: successful reads, and judge rejections of a real provider
# read (deterministic for identical text). NOT cached: provider errors
# (a retry may succeed) and the off state. Caveat, stated plainly:
# provider nondeterminism across seconds is suppressed within the TTL —
# the verify compares against the identical read, which is the point.
_READ_CACHE = {}
_READ_CACHE_TTL = 60.0
_READ_CACHE_MAX = 512


def _read_cache_get(text, allowed):
    key = (text, tuple(str(a) for a in (allowed or [])))
    hit = _READ_CACHE.get(key)
    if hit is None:
        return None
    if time.time() - hit[0] > _READ_CACHE_TTL:
        _READ_CACHE.pop(key, None)
        return None
    return dict(hit[1])


def _read_cache_put(text, allowed, core):
    key = (text, tuple(str(a) for a in (allowed or [])))
    now = time.time()
    for k in [k for k, v in list(_READ_CACHE.items())
              if now - v[0] > _READ_CACHE_TTL]:
        _READ_CACHE.pop(k, None)
    while len(_READ_CACHE) >= _READ_CACHE_MAX:
        oldest = min(_READ_CACHE, key=lambda k: _READ_CACHE[k][0])
        _READ_CACHE.pop(oldest, None)
    _READ_CACHE[key] = (now, core)


def _ai_signal_core(text):
    """The /read lane's core, shared by the HTTP handler and the gateway
    intake: read_signal + judge + canonical. Returns a dict; never raises."""
    try:
        import ai_reader
    except Exception as e:                              # noqa: BLE001
        return {"ok": False, "off": True,
                "why": "ai_reader missing: %s" % e}
    if not ai_reader.signal_available(CFG):
        return {"ok": False, "off": True, "why": "ai reader off"}
    allowed = CFG.get("allowed_symbols", []) or []
    cached = _read_cache_get(text, allowed)
    if cached is not None:
        return cached
    read = ai_reader.read_signal(text, allowed, CFG)
    ok, why, cleaned = ai_reader.judge(read, text, allowed)
    _log_reader_usage(read, "text", ok)
    if not ok:
        core = {"ok": False, "why": why, "read": read}
        # Cache only a judge verdict on a real read — never a provider
        # error, which a retry seconds later may legitimately clear.
        if isinstance(read, dict) and read.get("_provider") \
                and not read.get("_error"):
            _read_cache_put(text, allowed, core)
        return core
    core = {"ok": True, "canonical": ai_reader.canonical(cleaned),
            "read": cleaned, "raw_read": read,
            "confidence": cleaned.get("confidence", 0)}
    _read_cache_put(text, allowed, core)
    return core


def _ai_image_core(images, caption):
    """The /readimage lane's core, shared the same way."""
    try:
        import ai_reader
    except Exception as e:                              # noqa: BLE001
        return {"ok": False, "off": True,
                "why": "ai_reader missing: %s" % e}
    if not ai_reader.image_available(CFG):
        return {"ok": False, "off": True, "why": "ai reader off"}
    allowed = CFG.get("allowed_symbols", []) or []
    read = ai_reader.read_image(images, caption, allowed, CFG)
    if not isinstance(read, dict):
        return {"ok": False, "why": "no read"}
    if read.get("_error"):
        return {"ok": False, "why": read["_error"], "read": read}
    seen = str(read.get("_seen_text") or "")
    check_text = (str(caption or "") + "\n" + seen).strip()
    ok, why, cleaned = ai_reader.judge(read, check_text, allowed)
    if ok:
        _log_reader_usage(read, "image", ok=True)
    if not ok:
        return {"ok": False, "why": why, "seen": seen, "read": read}
    return {"ok": True, "canonical": ai_reader.canonical(cleaned),
            "read": cleaned, "raw_read": read, "seen": seen,
            "confidence": cleaned.get("confidence", 0)}


def _gw_ai_verify(text, sig):
    """The extension's double-check (aiVerify): an independent AI read must
    agree on ticker/strike/side or the entry is held. No opinion (AI off,
    no read) never blocks — same as the extension."""
    core = _ai_signal_core(text)
    if not core.get("ok") or not core.get("read"):
        return True
    a = core["read"]
    t_ok = (not a.get("ticker")
            or _gw_same_underlying(a.get("ticker"), sig.get("symbol")))
    k_ok = (a.get("strike") is None or sig.get("strike") is None
            or float(a.get("strike")) == float(sig.get("strike")))
    s_ok = (not a.get("side") or not sig.get("side")
            or str(a.get("side")).upper() == str(sig.get("side")).upper())
    return bool(t_ok and k_ok and s_ok)


def _gw_held_positions():
    """The BOOK's open room positions as {key: info}, hand trades excluded
    by the resolvers that use this (adopted + ownerless = Gian's own)."""
    if BOOK is None:
        return {}
    try:
        return BOOK.snapshot().get("positions") or {}
    except Exception:                                   # noqa: BLE001
        return {}


def _gw_key_who(key):
    return str(key or "").split("|")[0].lower()


def _gw_key_symbol(key):
    parts = str(key or "").split("|")
    return parts[1].upper() if len(parts) > 1 else ""


def _gw_is_hand(p, owner):
    return bool(p.get("adopted")) and owner in ("?", "gian", "")


def _gw_find_held(trader, symbol):
    """guards.js findHeld against the real BOOK: this trader's position in
    the symbol, else the only position in it, else None. Ambiguity refuses
    — guessing which position an add belongs to buys the wrong contract."""
    if not symbol:
        return None
    held = _gw_held_positions()
    who = caller_key(trader)
    sym = str(symbol).upper()
    ks = [k for k in held if _gw_key_symbol(k) == sym
          and not _gw_is_hand(held[k], _gw_key_who(k))]
    mine = [k for k in ks if caller_key(_gw_key_who(k)) == who]
    if len(mine) == 1:
        return held[mine[0]]
    if len(mine) > 1:
        mine.sort(key=lambda k: float(held[k].get("sent_at") or 0),
                  reverse=True)
        return held[mine[0]]
    return held[ks[0]] if len(ks) == 1 else None


def _gw_pick_held(trader):
    """guards.js pickHeld: the trader's own newest position, else the only
    position open. Never a hand trade."""
    held = _gw_held_positions()
    if not held:
        return None
    who = caller_key(trader)
    keys = [k for k in held if not _gw_is_hand(held[k], _gw_key_who(k))]
    theirs = [k for k in keys if caller_key(_gw_key_who(k)) == who]
    if theirs:
        theirs.sort(key=lambda k: float(held[k].get("sent_at") or 0),
                    reverse=True)
        return held[theirs[0]]
    return held[keys[0]] if len(keys) == 1 else None


def _gw_remember_loading(sig, author):
    if sig.get("action") != "PREPARE" or not sig.get("symbol"):
        return
    with _GW_LOCK:
        _GW_LOADED[caller_key(sig.get("caller") or author)] = {
            "symbol": sig.get("symbol"), "side": sig.get("side"),
            "strike": sig.get("strike"), "expiry": sig.get("expiry"),
            "ts": time.time(), "used": False}


def _gw_resolve_loaded(sig, author):
    """guards.js resolveLoaded: a bare fill price takes its contract from
    the same caller's LOADING call, inside the 4-hour window, named-ticker
    disagreement refused, second price on one load becomes an ADD."""
    if sig.get("symbol") or not sig.get("needs_loaded"):
        return sig
    who = caller_key(sig.get("caller") or author)
    with _GW_LOCK:
        loaded = dict(_GW_LOADED)
    key = who if who in loaded else None
    if key is None and len(loaded) == 1 and not who:
        key = next(iter(loaded))
    cand = loaded.get(key) if key else None
    if not cand:
        sig["why"] = ("they posted a fill price on its own and I can't find "
                      "the LOADING call that goes with it — nothing was sent")
        return sig
    win = (CFG.get("guards") or {}).get("loading_window_seconds")
    try:
        window_s = float(win)
    except (TypeError, ValueError):
        window_s = 14400.0
    age = time.time() - float(cand.get("ts") or 0)
    if window_s and age > window_s:
        sig["why"] = ("they posted a fill price on its own, but the last "
                      "LOADING call was %d minutes ago — too long ago to "
                      "assume it's the same trade, so nothing was sent"
                      % round(age / 60))
        return sig
    if not cand.get("symbol") or cand.get("strike") is None \
            or not cand.get("side"):
        sig["why"] = ("they posted a fill price on its own, and the LOADING "
                      "call before it didn't name a full contract either — "
                      "nothing was sent")
        return sig
    if sig.get("named_symbol") and str(sig["named_symbol"]).upper() \
            != str(cand["symbol"]).upper():
        sig["why"] = ("they said %s but the last LOADING I have for them "
                      "is %s — I won't buy a different ticker than the one "
                      "they named, so nothing was sent"
                      % (str(sig["named_symbol"]).upper(), cand["symbol"]))
        return sig
    if cand.get("used"):
        sig["action"] = "ADD"
        sig["needs_add"] = True
        sig["symbol"] = cand["symbol"]
        return _gw_resolve_add(sig, author)
    sig["symbol"] = cand["symbol"]
    sig["side"] = cand["side"]
    sig["strike"] = cand["strike"]
    sig["expiry"] = cand["expiry"]
    with _GW_LOCK:
        if key in _GW_LOADED:
            _GW_LOADED[key]["used"] = True
    sig["fire"] = True
    sig["why"] = ("entry: %s — they posted the price on its own, and "
                  "that's the contract %s loaded"
                  % (_gw_human(sig), sig.get("caller") or author or "they"))
    return sig


def _gw_resolve_add(sig, author):
    """guards.js resolveAdd: the contract comes from what the book holds,
    never from the add message; a full contract you're not in is an entry
    (the Boka dialect), a bare add with nothing held refuses."""
    if not sig.get("needs_add"):
        return sig
    who = sig.get("caller") or author
    if not sig.get("symbol"):
        p = _gw_pick_held(who)
        if p:
            sig["symbol"] = p.get("symbol")
    if not sig.get("symbol"):
        sig["why"] = ("they added to a position and didn't name it, and I "
                      "can't tell which one they meant — nothing was sent")
        return sig
    pos = _gw_find_held(who, sig["symbol"])
    if not pos:
        if sig.get("strike") is not None and sig.get("side") \
                and sig.get("expiry"):
            sig["action"] = "OPEN"
            sig["needs_add"] = False
            sig["qty"] = 1
            sig["fire"] = True
            sig["why"] = ("entry: OPEN %s %s%s %s (their \"added\" is an "
                          "entry — you're not in it)"
                          % (sig["symbol"], sig["strike"],
                             "C" if str(sig["side"]).startswith("C") else "P",
                             sig["expiry"]))
            return sig
        sig["why"] = ("they added to their %s, but you're not in it — "
                      "there's nothing to average into" % sig["symbol"])
        return sig
    sig["side"] = pos.get("side")
    sig["strike"] = pos.get("strike")
    sig["expiry"] = pos.get("expiry")
    sig["qty"] = 1
    sig["fire"] = True
    their_avg = sig.get("limit")
    sig["limit"] = None
    sig["why"] = ("averaging into %s%s" % (
        sig["symbol"],
        "" if their_avg is None else
        ", their average across both is now %.2f" % float(their_avg)))
    return sig


def _gw_resolve_reenter(sig, author):
    """guards.js resolveReenter: complete a "same ones" re-entry from the
    held position or the last call on record; never double up."""
    if not sig.get("reenter") or sig.get("action") != "OPEN":
        return sig
    if (CFG.get("guards") or {}).get("follow_reentries") is False:
        sig["fire"] = False
        sig["needs_position"] = False
        sig["why"] = ('a re-entry ("same ones") — follow_reentries is '
                      "off, nothing sent")
        return sig
    who = sig.get("caller") or author
    sym = str(sig.get("symbol") or "").upper()
    ref = _gw_find_held(who, sym)
    if ref is None:
        with _GW_LOCK:
            ref = _GW_LASTCALL.get((caller_key(who), sym))
    if ref:
        if sig.get("side") is None:
            sig["side"] = ref.get("side")
        if sig.get("strike") is None:
            sig["strike"] = ref.get("strike")
        if not sig.get("expiry"):
            sig["expiry"] = ref.get("expiry")
        if sig.get("limit") is None and ref.get("limit") is not None:
            sig["limit"] = ref.get("limit")
    sig["needs_position"] = False
    if not sig.get("symbol") or sig.get("strike") is None \
            or not sig.get("side") or not sig.get("expiry"):
        sig["fire"] = False
        sig["why"] = ('a "same ones" re-entry I could not complete — no '
                      "earlier %s call on record to copy the contract from"
                      % sym)
        return sig
    cur = _gw_find_held(who, sym)
    if cur and str(cur.get("side")) == str(sig.get("side")) \
            and float(cur.get("strike") or 0) == float(sig["strike"]) \
            and str(cur.get("expiry") or "") == str(sig["expiry"]):
        sig["fire"] = False
        sig["why"] = ('a "same ones" re-entry but you are already in %s '
                      "%s%s — not doubling up"
                      % (sym, sig["strike"],
                         "C" if sig["side"] == "CALLS" else "P"))
        return sig
    sig["fire"] = True
    sig["why"] = "re-entry: %s — same contract they last called" \
        % _gw_human(sig)
    return sig


def _gw_resolve_symbol(sig, author):
    """guards.js resolveSymbol, core: a bare trim/close names no ticker —
    the trader's own position answers, else the only position open."""
    if not sig.get("needs_position"):
        return sig
    p = _gw_pick_held(sig.get("caller") or author)
    if not p:
        sig["why"] = ("a trim with no ticker in it, and I can't tell which "
                      "position they meant — nothing was sent")
        return sig
    sig["symbol"] = p.get("symbol")
    sig["needs_position"] = False
    sig["fire"] = True
    sig["why"] = ("%s %s — they didn't name it, but it's the position %s "
                  "put you in" % (
                      "trimming" if sig.get("action") == "TRIM" else "closing",
                      sig["symbol"], sig.get("caller") or author or "they"))
    return sig


def _gw_fill_from_position(sig, author):
    """guards.js fillFromPosition: a bare exit takes its contract (and, on
    a CLOSE, its quantity) from the held position."""
    p = _gw_find_held(sig.get("caller") or author, sig.get("symbol"))
    if not p:
        return sig
    if sig.get("strike") is None:
        sig["strike"] = p.get("strike")
    if not sig.get("side"):
        sig["side"] = p.get("side")
    if not sig.get("expiry"):
        sig["expiry"] = p.get("expiry")
    if sig.get("action") == "CLOSE":
        sig["qty"] = max(1, int(p.get("qty") or 1))
    return sig


def _gw_human(sig):
    bits = [str(sig.get("action") or "?"), str(sig.get("symbol") or "?")]
    if sig.get("strike") is not None:
        bits.append("%s%s" % (sig["strike"],
                              "C" if str(sig.get("side") or "")
                              .startswith("CALL") else "P"))
    if sig.get("expiry"):
        bits.append(str(sig["expiry"]))
    if sig.get("limit") is not None:
        bits.append("@ %s" % sig["limit"])
    return " ".join(bits)


def _gw_entry_mode():
    mode = str(_gw_cfg().get("entry_mode") or "").lower()
    if mode == "instant":
        return None
    if mode == "pullback":
        return "pullback"
    return "pullback" if CFG.get("rn_pullback_all") is not False else None


def _gw_build_order(sig, qty, author, posted_s, mid, room_label, live,
                    sibling=False):
    """sendOrder()'s order dict, field for field — the bridge cannot tell
    a gateway order from an extension order except by source, which is
    the point: same fields, same gauntlet, same book."""
    return {
        "action": sig.get("action"), "symbol": sig.get("symbol"),
        "side": sig.get("side"), "qty": qty,
        "strike": sig.get("strike"), "expiry": sig.get("expiry"),
        "limit": sig.get("limit"),
        "trader": sig.get("caller") or author or "?",
        "avg": sig.get("avg"),
        "reenter": bool(sig.get("reenter")),
        "reenter_limit": sig.get("reenter_limit"),
        "pct": sig.get("pct"),
        "kind": sig.get("kind") or "", "direction": sig.get("direction"),
        "their_stop": sig.get("their_stop"),
        "their_target": sig.get("their_target"),
        "usd": sig.get("usd"), "be": bool(sig.get("be")),
        "source": "gateway", "raw": sig.get("raw") or "",
        "ts": int(time.time() * 1000),
        "message_id": str(mid or ""), "sibling": bool(sibling),
        "alert_at": posted_s, "seen_at": time.time(),
        "coid": "g" + _gw_hashlib.sha1(
            ("%s|%s|%s" % (mid, time.time(), os.urandom(6).hex()))
            .encode()).hexdigest()[:16],
        "live": bool(live), "swing": bool(sig.get("swing")),
        # Round-number pullback is one global switch in the extension's
        # Strategies tab (chrome storage — the bridge cannot see it). The
        # gateway mirrors the same default (ON unless explicitly off) and
        # gateway_reader.entry_mode overrides when Gian flips the tab:
        # "instant" → no pullback, "pullback" → pullback.
        "entry_mode": _gw_entry_mode(),
        "room": room_label,
    }


def _gw_stale_refusal(sig, posted_s, when):
    """The 3-minute stale-entry refusal (8/24 MSFT lesson), entries only.
    Returns a log line or None."""
    if sig.get("action") not in ("OPEN", "ADD"):
        return None
    if not posted_s:
        return None
    age = time.time() - float(posted_s)
    if age <= _GW_STALE_S:
        return None
    return ("that call is %d minutes old %s — entries don't fire late, "
            "so nothing was sent" % (round(age / 60), when))


def gateway_intake(body):
    """One gateway message → the same decision the extension would make.

    Returns (http_status, payload). The HTTP handler is a shell around
    this so tests drive the real logic without a socket."""
    arrived = time.time()
    body = body if isinstance(body, dict) else {}
    mid = str(body.get("mid") or "")
    cid = str(body.get("channelId") or "")
    event = str(body.get("event") or "create")
    text = str(body.get("text") or "")
    author = str(body.get("author") or "?")
    images = body.get("images") or []
    reply = bool(body.get("reply"))

    def _epoch(v):
        try:
            v = float(v)
        except (TypeError, ValueError):
            return None
        return v / 1000.0 if v > 1e12 else v

    posted_s = _epoch(body.get("postedAt"))
    received_s = _epoch(body.get("receivedAt"))
    room = _gw_room_by_id(cid)
    label = str(room.get("label")) if room else cid

    def rec(outcome):
        _gw_record_arrival(mid, "gateway", posted_s, arrived, event,
                           outcome, channel_id=cid, room=label,
                           received_at=received_s)

    # 1. THE KILL SWITCH, FIRST. Disabled means the gateway is not an
    # ingestion path at all — no parse, no claim, no noise in trades.log.
    if not _gw_enabled():
        rec("disabled")
        return 200, {"ok": False, "why": "gateway disabled"}
    if room is None:
        rec("unknown_room")
        return 200, {"ok": False, "why": "unknown channel"}
    if str(room.get("state")) != "on":
        rec("room_off")
        return 200, {"ok": False, "why": "room off"}
    if event == "delete":
        note("GATEWAY  a message was deleted in %s — nothing trades on a "
             "deletion; any position from it stays with the ratchet" % label)
        rec("deleted")
        return 200, {"ok": True, "why": "delete recorded"}
    # 2. BACKFILL SUPPRESSION. Anything posted before the gateway
    # connected (minus a 60s grace for clock skew) is comparison-only:
    # a resumed session replays what it missed, and yesterday's call is
    # not a trade. The stale gate below would catch most of these; this
    # catches the ones inside 3 minutes of a reconnect.
    with _GW_LOCK:
        connected_at = _GW_STATE["connected_at"]
    if posted_s and connected_at and posted_s < connected_at - 60:
        rec("backfill")
        return 200, {"ok": True, "why": "backfill — comparison only"}
    # 3. PARSE with the production parser, per-room config, relay unwrap.
    cfg, author = _gw_parse_cfg(room, author, text)
    try:
        sig = _gw_parse(text, cfg)
    except _GwParseUnavailable as e:
        note("GATEWAY  parser unavailable (%s) — standing down, the "
             "extension carries this one" % e)
        rec("parse_unavailable")
        return 200, {"ok": False, "why": "parser unavailable"}
    # 4. REPLY GATE (Vero exception ported): a reply quotes an older
    # message; the words are a repeat, not a fresh call.
    if reply:
        vero_real = cid in _GW_VERO_IDS and sig.get("action") and (
            (sig["action"] == "OPEN" and sig.get("symbol")
             and sig.get("strike") is not None)
            or (sig["action"] != "OPEN" and sig.get("symbol")))
        if not vero_real:
            if sig.get("action"):
                note("GATEWAY  that's a REPLY quoting an older message in "
                     "%s — not a fresh call, so nothing was sent" % label)
            rec("reply")
            return 200, {"ok": True, "why": "reply — not a fresh call"}
    # 5. STALE GATE, before any slow lane spends time on a dead call.
    stale = _gw_stale_refusal(sig, posted_s, "(a re-scan or slow tab "
                              "brought it back)")
    if stale:
        note("GATEWAY  stale · %s — %s" % (sig.get("caller") or author,
                                           stale))
        rec("stale")
        return 200, {"ok": True, "why": "stale entry refused"}
    posted_avg = sig.get("limit") if sig.get("action") == "ADD" else None
    # 6. AI LANE on a regex miss, then the image lane — same order, same
    # 0.6 confidence hold as the extension (12/6: missing confidence
    # HOLDS, never auto-fires).
    if not sig.get("action") and not reply and _gw_looks_trade_like(text):
        core = _ai_signal_core(text)
        if core.get("ok") and core.get("canonical"):
            try:
                sig2 = _gw_parse(core["canonical"], cfg)
            except _GwParseUnavailable:
                sig2 = {}
            if sig2.get("action"):
                conf = core.get("confidence") or 0
                if not (conf >= _GW_CONF_HOLD):
                    note("GATEWAY  AI read this as \"%s\" but wasn't sure "
                         "(%d%%) — held for review, nothing sent (%s: %s)"
                         % (core["canonical"], round(conf * 100), author,
                            text[:60]))
                    rec("ai_held")
                    return 200, {"ok": True, "why": "AI read held"}
                sig2["raw"] = text
                sig = sig2
    if not sig.get("action") and not reply and images:
        core = _ai_image_core(images, text)
        if core.get("ok") and core.get("canonical"):
            try:
                sig3 = _gw_parse(core["canonical"], cfg)
            except _GwParseUnavailable:
                sig3 = {}
            if sig3.get("action"):
                conf = core.get("confidence") or 0
                if not (conf >= _GW_CONF_HOLD):
                    note("GATEWAY  read a screenshot as \"%s\" but wasn't "
                         "sure (%d%%) — held for review, nothing sent "
                         "(%s)" % (core["canonical"], round(conf * 100),
                                   author))
                    rec("ai_held")
                    return 200, {"ok": True, "why": "AI image read held"}
                sig3["raw"] = text or core.get("seen") or ""
                sig = sig3
    # 7. STALE RE-CHECK after the slow lanes (12/6 extension rule).
    stale = _gw_stale_refusal(sig, posted_s, "(it aged past 3 minutes "
                              "during the AI read)")
    if stale:
        note("GATEWAY  stale · %s — %s" % (sig.get("caller") or author,
                                           stale))
        rec("stale")
        return 200, {"ok": True, "why": "stale entry refused"}
    # 8. RESOLVERS — the two-message shapes, against the real BOOK.
    if sig.get("needs_position"):
        sig = _gw_resolve_symbol(sig, author)
    if sig.get("reenter"):
        sig = _gw_resolve_reenter(sig, author)
    if sig.get("action") == "PREPARE":
        _gw_remember_loading(sig, author)
        rec("prepare")
        return 200, {"ok": True, "why": "loading remembered"}
    if sig.get("needs_loaded"):
        sig = _gw_resolve_loaded(sig, author)
    if sig.get("needs_add"):
        sig = _gw_resolve_add(sig, author)
    # The ADD completion the extension does after resolveAdd: their
    # blended average rides as avg (the bridge back-solves the add's real
    # price), never as the limit.
    if sig.get("action") == "ADD":
        pos = _gw_find_held(sig.get("caller") or author, sig.get("symbol"))
        if pos:
            sig["side"] = pos.get("side")
            sig["strike"] = pos.get("strike")
            sig["expiry"] = pos.get("expiry")
            sig["avg"] = posted_avg
            sig["limit"] = None
            sig["fire"] = True
        elif not sig.get("fire"):
            rec("add_not_held")
            return 200, {"ok": True, "why": sig.get("why") or "not held"}
    # 9. ENTRIES ONLY — the same backstop process_order applies, said
    # here first so the log names the gateway as the path that heard it.
    xp = str(EXEC.get("exit_policy") or CFG.get("exit_policy")
             or "entries_only").lower()
    if xp != "full" and sig.get("action") in ("TRIM", "STOPMOVE", "CLOSE"):
        note("EXIT-IGNORED %s %s — entries only: the ratchet owns the "
             "exit (%s said: %s) [gateway]"
             % (sig["action"], sig.get("symbol") or "?",
                str(sig.get("caller") or author)[:30],
                text[:100].replace("\n", " ")))
        rec("exit_ignored")
        return 200, {"ok": True, "why": "entries only"}
    # 10. READ-ONLY ROOMS: read, write it down, send nothing.
    if cfg.get("read_only"):
        if sig.get("action"):
            note("GATEWAY  read-only · %s — would have read this as: %s "
                 "(%s)" % (sig.get("caller") or author, _gw_human(sig),
                           sig.get("why") or ""))
        rec("readonly")
        return 200, {"ok": True, "why": "read-only room"}
    if not sig.get("action") or not sig.get("fire"):
        if sig.get("action"):
            note("GATEWAY  %s — %s (%s: %s)"
                 % (_gw_human(sig), sig.get("why") or "not fired",
                    author, text[:60]))
        rec("no_fire")
        return 200, {"ok": True, "why": sig.get("why") or "no call"}
    # 11. FUTURES SWITCH + CALLER GATES (server-checkable subset; the
    # popup caller switch is enforced again in _place_impl).
    if sig.get("kind") == "future" and EXEC.get("futures_enabled") is False:
        note("GATEWAY  %s — futures switch is explicitly off; read and "
             "logged, nothing sent" % _gw_human(sig))
        rec("futures_off")
        return 200, {"ok": True, "why": "futures off"}
    caller = sig.get("caller") or author
    follow = [str(x).lower() for x in (CFG.get("follow_admins") or [])]
    if follow and str(caller).lower() not in follow:
        rec("not_followed")
        return 200, {"ok": True, "why": "caller not followed"}
    # 12. AI VERIFY on entries — the extension's double-check, same
    # default (on), settings-overridable for the trial.
    if sig["action"] in ("OPEN", "ADD") \
            and _gw_cfg().get("ai_verify", True) is not False:
        if not _gw_ai_verify(text, sig):
            note("GATEWAY  double-check disagrees on %s — held for "
                 "review, nothing sent (%s: %s)"
                 % (_gw_human(sig), author, text[:60]))
            rec("verify_held")
            return 200, {"ok": True, "why": "AI verify held"}
        stale = _gw_stale_refusal(sig, posted_s, "(it aged past 3 "
                                  "minutes during the double-check)")
        if stale:
            note("GATEWAY  stale · %s — %s" % (caller, stale))
            rec("stale")
            return 200, {"ok": True, "why": "stale entry refused"}
    if sig["action"] == "CLOSE":
        sig = _gw_fill_from_position(sig, author)
    live = _gw_room_live(room)
    testing = not live
    # 13. "ALL OUT" FAN-OUT (exit_policy full only reaches here): one
    # CLOSE per position this trader holds, each its own order.
    if sig.get("all") and sig["action"] == "CLOSE":
        held = _gw_held_positions()
        mine = [(k, p) for k, p in held.items()
                if caller_key(_gw_key_who(k)) == caller_key(caller)
                and not _gw_is_hand(p, _gw_key_who(k))]
        if not mine:
            rec("no_fire")
            return 200, {"ok": True, "why": "nothing held to close"}
        if not _gw_claim(mid, text, "gateway"):
            rec("duplicate")
            return 200, {"ok": True, "why": "duplicate"}
        sent = 0
        for _k, p in mine:
            one = dict(sig, symbol=p.get("symbol"), side=p.get("side"),
                       strike=p.get("strike"), expiry=p.get("expiry"),
                       qty=max(1, int(p.get("qty") or 1)), all=False)
            order = _gw_build_order(one, one["qty"], author, posted_s,
                                    mid, label, live)
            status, _msg = process_order(order)
            sent += 1 if status == 200 else 0
        rec("fired" if sent else "refused")
        return 200, {"ok": bool(sent), "why": "all-out fan-out"}
    # 14. SIZING — the extension's formula: strategy on → 1; testing →
    # 5 (futures 3); live → clampQty (entries 1, exits the held count).
    strat_on = bool((CFG.get("strategy") or {}).get("enabled"))
    if strat_on and sig["action"] in ("OPEN", "ADD"):
        qty = 1
    elif testing and sig["action"] in ("OPEN", "ADD"):
        qty = 3 if sig.get("kind") == "future" else int(sig.get("qty") or 5)
    elif sig["action"] in ("CLOSE", "TRIM"):
        qty = max(1, int(sig.get("qty") or 1))
    else:
        qty = 1
    # 15. DUPLICATE PEEK, ECHO, CLAIM. The peek only orders the labels:
    # the same MESSAGE arriving twice is a duplicate; the same CALL in a
    # different message is an echo. The claim itself stays atomic below.
    with _GW_LOCK:
        _seen = (str(mid), _gw_text_hash(text)) in _GW_SEEN if mid else False
    if _seen:
        note("DEDUP    gateway copy of %s in %s dropped — the extension "
             "path claimed this message first" % (mid, label))
        rec("duplicate")
        return 200, {"ok": True, "why": "duplicate"}
    # The claim is the arbitration: taken only now, with a fireable
    # order in hand, so a gateway parse that produces nothing never
    # blocks the extension's copy of the same message.
    if _gw_echo_seen(sig, caller):
        note("GATEWAY  %s — that exact call (same contract, same price) "
             "already ran today; reads like a repost, not a new trade"
             % _gw_human(sig))
        rec("echo")
        return 200, {"ok": True, "why": "echo"}
    if not _gw_claim(mid, text, "gateway"):
        note("DEDUP    gateway copy of %s in %s dropped — the extension "
             "path claimed this message first" % (mid, label))
        rec("duplicate")
        return 200, {"ok": True, "why": "duplicate"}
    _gw_echo_record(sig, caller)
    _gw_note_lastcall(caller, sig.get("symbol"), sig.get("side"),
                      sig.get("strike"), sig.get("expiry"),
                      sig.get("limit"))
    # 16. FIRE through the identical gauntlet.
    order = _gw_build_order(sig, qty, author, posted_s, mid, label, live)
    status, msg = process_order(order)
    rec("fired" if status == 200 else "refused")
    # 17. SECOND STRIKE legs — one contract each, only after leg one was
    # accepted, sibling-flagged so the registry lets them through.
    if status == 200 and sig.get("also"):
        for leg2 in sig["also"]:
            leg = dict(sig, strike=leg2.get("strike"),
                       side=leg2.get("side") or sig.get("side"),
                       expiry=(sig.get("expiry")
                               if leg2.get("expiry") is None
                               else leg2.get("expiry")),
                       limit=(leg2.get("limit")
                              if leg2.get("limit") not in (None, 0)
                              else sig.get("limit")),
                       also=[])
            _gw_claim(mid, text, "gateway", sibling=True)
            order2 = _gw_build_order(leg, 1, author, posted_s, mid,
                                     label, live, sibling=True)
            status2, _msg2 = process_order(order2)
            _gw_record_arrival(mid, "gateway", posted_s, time.time(),
                               event,
                               "sibling_fired" if status2 == 200
                               else "sibling_refused",
                               channel_id=cid, room=label,
                               received_at=received_s)
    return 200, {"ok": status == 200, "why": msg, "status": status}


def _gw_heartbeat(body):
    """The reader's 10-second pulse. Tracks connected_at for the backfill
    gate and names the recovery when an outage ends."""
    now = time.time()
    body = body if isinstance(body, dict) else {}
    connected = bool(body.get("connected"))
    with _GW_LOCK:
        was_outage = _GW_STATE["outage"]
        was_connected = _GW_STATE["connected"]
        _GW_STATE["last_heartbeat"] = now
        _GW_STATE["connected"] = connected
        _GW_STATE["ever"] = True
        if connected and not was_connected:
            ca = body.get("connectedAt")
            try:
                ca = float(ca) / 1000.0 if float(ca) > 1e12 else float(ca)
            except (TypeError, ValueError):
                ca = now
            _GW_STATE["connected_at"] = min(ca, now)
        if connected:
            _GW_STATE["outage"] = False
    if connected and was_outage:
        note("GATEWAY BACK — gateway path carrying ingestion again "
             "(the extension never stopped)")
    return {"ok": True, "enabled": _gw_enabled()}


def _gw_failover_check():
    """One pass of the failover watch. Returns True when it named an
    outage. Split from the loop so tests drive the real logic."""
    if not _gw_enabled():
        with _GW_LOCK:
            _GW_STATE["outage"] = False
        return False
    with _GW_LOCK:
        ever = _GW_STATE["ever"]
        last = _GW_STATE["last_heartbeat"]
        outage = _GW_STATE["outage"]
    if not ever or outage or not last:
        return False
    silent = time.time() - last
    if silent <= 30:
        return False
    try:
        import market_hours as _mh
        open_now = _mh.is_open("option") or _mh.is_open("future")
    except Exception:                                   # noqa: BLE001
        open_now = True
    if not open_now:
        return False
    with _GW_LOCK:
        _GW_STATE["outage"] = True
    note("GATEWAY SILENT — no gateway heartbeat for %ds; "
         "extension path carrying ingestion" % int(silent))
    return True


def _gw_failover_watch():
    """Names the failover when it happens. Orders never depend on this
    thread — the extension carries ingestion either way; the log line is
    the record that the safety architecture did its job."""
    while True:
        try:
            time.sleep(10)
            _gw_failover_check()
        except Exception:                               # noqa: BLE001
            time.sleep(5)


def _gw_start_failover_watch():
    t = threading.Thread(target=_gw_failover_watch, daemon=True,
                         name="gateway-failover-watch")
    t.start()
    return t



def place(order):
    """Retry-safe wrapper around the real placement. The extension retries an
    order the socket refused (a bridge restart). If a retry lands after a first
    copy was already handled, return that first result instead of placing the
    same real trade twice. OPEN/ADD/TRIM/CLOSE/STOPMOVE are all deduped
    (H11, 12/6 audit): a TRIM whose response was lost is NOT idempotent — the
    retry would sell a second chunk — and a retried CLOSE/STOPMOVE must
    replay the first result, not re-run against a book that already moved."""
    # ALERT TAPE (9/11) — FIRST LINE, ON PURPOSE. Every parsed entry gets its
    # contract registered for price recording HERE, before anything has
    # decided whether it will fill. Filled, refused for buying power, paper,
    # a pullback that never triggers, a TEST room, a swing that is paused —
    # all of them come through this function, and all of them get recorded.
    # Put anywhere below, it would only tape the alerts that survived, which
    # is exactly the hole this exists to close (289 of 326 alerts had no
    # price record at all). Registering is a set insert and a line of CSV:
    # it sends no request, and it cannot change what happens to the order.
    _alert_tape_register(order)
    _alert_trend_log(order)
    coid = str(order.get("coid") or "").strip()
    dedupe = coid and order.get("action") in (
        "OPEN", "ADD", "TRIM", "CLOSE", "STOPMOVE")
    _my_event = None
    if dedupe:
        # F10 (9/11 audit): claim the coid HERE, inside the lock, before
        # _place_impl ever runs — not after it returns. The old code read
        # "is there a prior result" and wrote "here is the result" as two
        # separate unlocked steps, so two requests for the same coid that
        # both arrived before either finished both read "no prior" and both
        # dispatched a real order. Whichever thread gets the lock first now
        # writes an _INFLIGHT placeholder immediately; a second thread for
        # the same coid sees that placeholder and WAITS on this thread's
        # Event instead of racing it to _place_impl.
        with _RECENT_LOCK:
            now = time.time()
            for _c in [c for c, v in list(_RECENT_COIDS.items())
                       if now - v[0] > 60 and v[1] is not _INFLIGHT]:
                _RECENT_COIDS.pop(_c, None)
            prior = _RECENT_COIDS.get(coid)
            if prior is not None and prior[1] is _INFLIGHT:
                _wait_ev = prior[2]
            elif prior is not None:
                note("DEDUP    ignored a repeat of %s (retry) — not placed twice"
                     % coid)
                return prior[1]
            else:
                owned, previous = _REQUEST_JOURNAL.begin(coid)
                if not owned:
                    return previous
                _wait_ev = None
                _my_event = threading.Event()
                _RECENT_COIDS[coid] = (now, _INFLIGHT, _my_event)
        if _wait_ev is not None:
            # Someone else already has this coid in flight — wait for THEIR
            # result rather than dispatching a second, real, order.
            _wait_ev.wait(30)
            with _RECENT_LOCK:
                _settled = _RECENT_COIDS.get(coid)
            if _settled is not None and _settled[1] is not _INFLIGHT:
                note("DEDUP    ignored a concurrent repeat of %s — not "
                     "placed twice" % coid)
                return _settled[1]
            return (False, "a duplicate of this order was already in "
                    "flight and never resolved in 30s — refusing rather "
                    "than risking two sends")
    # (same-contract echo guard lives in _place_impl — ECHO, 20s window)
    try:
        with _DISPATCH_GATE:
            result = _place_impl(order)
    except Exception:                                   # noqa: BLE001
        result = (False, "internal error placing the order")
        raise
    finally:
        # Whatever happened — filled, refused, or an exception this
        # function isn't even supposed to be able to raise — release
        # anyone waiting on this coid. A stuck placeholder would otherwise
        # make every retry of a dead request wait the full 30s for nothing.
        if _my_event is not None:
            try:
                _REQUEST_JOURNAL.finish(coid, result)
            except Exception as journal_error:
                note("DEDUP    could not persist outcome: %s; reservation retained"
                     % str(journal_error)[:120])
            with _RECENT_LOCK:
                _RECENT_COIDS[coid] = (time.time(), result)
            _my_event.set()
    # UNDERLYING hard stop (his INTC alert, 8/18): an accepted OPTIONS entry
    # that carried "stop loss under $X" gets a stock watcher — see
    # _underlying_stop_watch. Futures keep their own broker-side levels.
    try:
        ok0 = bool(result[0]) if isinstance(result, tuple) else False
        if (ok0 and order.get("action") == "OPEN"
                and (order.get("kind") or "option") != "future"
                and order.get("their_stop")):
            _ensure_underlying_stop_watch(order)
    except Exception:                                   # noqa: BLE001
        pass
    # ALERT DECAY (9/7) — sample this contract's mid at +1s/+5s/+30s/+60s
    # after the CALLER POSTED, and record each against the price he quoted.
    # It answers "should we chase or wait?" from our own rooms instead of
    # from somebody's blog, and nobody in this field has published it.
    #
    # FREE ON PURPOSE: it reads the quote bus CACHE only, never asks for a
    # new snapshot. The contract is already being watched because we just
    # bought it, so this costs zero of the 60/min option-snapshot budget.
    # (Sampling alerts we REFUSED is the more valuable version and is not
    # free — it would put an unwatched contract on the bus. Deliberately
    # not done here; that is a decision about quota, not a missing feature.)
    try:
        # BOOK.quotes IS the bus (build_book sets it: "BOOK.quotes = QUOTES").
        # This used to reference a bare `QUOTES` name that only exists as a
        # LOCAL inside build_book() -- a NameError on every call, eaten by
        # this same except, so alert decay never taped a single sample
        # (found in the 9/11 audit, same shape as the under-stop bug above).
        _qb = getattr(BOOK, "quotes", None) if BOOK is not None else None
        if (ok0 and order.get("action") == "OPEN"
                and (order.get("kind") or "option") != "future"
                and _qb is not None):
            import telemetry as _tm

            # This was an EIGHTH hand-rolled OCC builder, written inline here
            # on 9/6 because "the only builders in this file are nested
            # inside other scopes". That reasoning was the problem, not the
            # solution. One import now. (9/7)
            try:
                from occ import build as _occ_b
                _occ = _occ_b(str(order.get("symbol") or "").upper(),
                              order.get("expiry"), order.get("side"),
                              order.get("strike"))
            except (ValueError, TypeError):
                _occ = None

            def _decay_quote(_p, _o=_occ, _qb=_qb):
                # QUOTES.get returns (ASK, BID, row) — ask first. Getting
                # that backwards would have taped every mid inverted and
                # the whole decay curve would have been quietly wrong.
                if not _o:
                    return None
                ask, bid, _row = _qb.get(_o)
                try:
                    if ask is None or bid is None:
                        return None
                    return (float(bid), float(ask))     # watch_decay wants (bid, ask)
                except (TypeError, ValueError):
                    return None

            if _occ:
                _d = dict(order)
                _d["their_price"] = order.get("limit")
                _tm.watch_decay(_d, _decay_quote)
    except Exception:                                   # noqa: BLE001
        pass
    # INDEX MIRROR SHADOW (9/13) — ALWAYS ON, switch or no switch. One row per
    # SPY/QQQ entry with whatever the option order actually did, so
    # futures_mirror_daily.py can score the idea tonight without waiting for
    # master_alerts.csv to be rebuilt. Writing a line of CSV, after the order
    # has already been decided: it cannot change anything.
    try:
        index_mirror.record(order, (result[1] if isinstance(result, tuple)
                                    else result), note)
    except Exception:                                   # noqa: BLE001
        pass
    return result


def _stop_file_set():
    """The kill switch. F09 (9/11 audit): this used to be checked ONLY in
    do_POST, before the request body was even parsed — which stops an
    order that arrives over HTTP, but a PULLBACK that was already armed
    before STOP was dropped in the folder calls _place_impl() straight
    from its own watcher thread, never through do_POST, so creating STOP
    mid-wait did nothing to it. One function, called at every place an
    order can actually reach the broker."""
    return (os.path.exists(os.path.join(HERE, "STOP"))
            or os.path.exists(os.path.join(HERE, "STOP.txt")))


def _entry_state_refusal(action, state):
    """H5 (12/6 audit): the book-state guard an entry buy never had.

    entry_sent() treats only a FILLED predecessor as "adding"; a WORKING
    predecessor is overwritten wholesale — new order_id, qty reset — and the
    first resting bid is orphaned: both fill-watchers probe the second
    order, the first is never cancelled at its deadline, and it can fill
    hours later into a trade the room has left. So: OPEN/ADD refuse while
    a bid on this key is WORKING, and OPEN refuses when the key is already
    FILLED (the UBER RULE's "one contract, one entry" — an ADD is the way
    to size up, and re-entry after a DONE state stays allowed). The ECHO
    window below remains the cross-trader guard. Returns a refusal
    sentence, or None to proceed."""
    if action not in ("OPEN", "ADD"):
        return None
    if state == positions.WORKING:
        return ("a bid on this contract is still resting — this %s was "
                "refused so it can't overwrite the working order and "
                "orphan the first bid" % action)
    if action == "OPEN" and state == positions.FILLED:
        return ("already holding this contract — a second OPEN was "
                "refused (one contract, one entry; an ADD is the way "
                "to size up)")
    return None


def _place_impl(order):
    """Returns (ok, message). Never raises — a crash here would look to the
    extension exactly like a rejected order, and you'd never know which."""
    if _stop_file_set():
        note("BLOCKED  the STOP file is here, so nothing goes out (%s)"
             % order.get("action"))
        return False, "the STOP file is in the folder — nothing fires"
    sym = str(order.get("symbol", "")).upper()
    action = order.get("action")
    # INDEX MIRROR (9/13) — OFF by default. When the switch is on, a SPY/QQQ
    # option ENTRY is REPLACED here by a one-contract MES/MNQ futures order
    # (calls long, puts short) and then runs the ordinary futures route: the
    # hours guard, the book, _entry_clears_stop, the hand-trade rule, the echo
    # lock and the room's own LIVE/TESTING toggle all still apply, because from
    # this line down it is indistinguishable from a futures call a room posted.
    # While the switch is off index_mirror.convert() returns before it reads
    # anything and the order is untouched. See index_mirror.py.
    if (index_mirror.enabled(CFG) and index_mirror.eligible(order, CFG)
            and not index_mirror.live_exit_ready(CFG)):
        note("MIRROR   refused: no broker-side exit for a mirrored entry (NinjaTrader "
             "must be the only futures broker on, with an ATM template per micro)")
        return False, ("index mirror unavailable: no broker-side exit — NinjaTrader "
                       "only, with an ATM template named for the micro")
    try:
        if index_mirror.convert(order, CFG, note):
            sym = str(order.get("symbol", "")).upper()
        elif order.get("mirror_block"):
            # The mirror is ON and could not price the level (no fresh
            # NinjaTrader quote). The caller chose futures; buying the option
            # instead would be a different trade nobody asked for.
            return False, order["mirror_block"]
    except Exception as _mie:                           # noqa: BLE001
        note("MIRROR   conversion failed (%s) — the option order stands"
             % str(_mie)[:90])
    # ENTRY SLACK (9/15) — OFF and ACTIVATION BLOCKED, gated like the index
    # mirror above. execution.entry_slack_pct is the ONE number, read through
    # the ONE reader (entry_slack.armed); 0 is today's rule and is silent. Any
    # other value refuses to arm and says so once per order — the entry still
    # goes out at the caller's price or better, because a setting that is
    # quietly doing nothing must never look like one that is quietly doing
    # something. reference/entry_slack_replay.py measures what crossing would
    # have done, every day, and nothing here crosses until it earns it.
    try:
        _slack_armed, _slack_why = entry_slack.armed(CFG)
        if _slack_why:
            note(_slack_why)
    except Exception as _ese:                           # noqa: BLE001
        note("SLACK    switch unreadable (%s) — the entry rests at the "
             "caller's price" % str(_ese)[:90])
    key = find_key(order) if BOOK is not None else tkey(order)

    # H5 (12/6 audit): refuse an entry that would overwrite a WORKING bid
    # or double-enter a FILLED key. See _entry_state_refusal.
    if action in ("OPEN", "ADD") and BOOK is not None:
        try:
            _state_refusal = _entry_state_refusal(action, BOOK.state_of(key))
        except Exception:                               # noqa: BLE001
            _state_refusal = None
        if _state_refusal:
            note("REFUSED  %s %s — %s" % (action, sym, _state_refusal))
            return False, _state_refusal

    # Final session policy lives on the bridge too, at the dispatch boundary.
    # The extension remains the friendly early warning; this is the authority
    # for holidays, half-days, late-close symbols, and delayed pullback entries.
    _hours_cfg = CFG.get("guards") or {}
    if (action in ("OPEN", "ADD") and not order.get("test")
            and _hours_cfg.get("regular_hours_only", True)):
        try:
            import market_hours as _mh
            _kind = order.get("kind") or "option"
            if not _mh.is_open(_kind, sym):
                note("HOURS    %s %s refused — the shared market calendar "
                     "says this session is closed" % (action, sym))
                return False, ("the market session for %s is closed right now "
                               "(shared holiday/half-day calendar)" % sym)
        except Exception as _he:                        # noqa: BLE001
            note("HOURS    calendar unavailable (%s) — refusing %s %s"
                 % (str(_he)[:70], action, sym))
            return False, "could not verify market hours, so no entry was sent"

    # STOPMOVE (8/29, his annotation: "Tesla three fifty one new stop
    # loss" = the UNDERLYING price 351 is the new stop). Updates the
    # trader's held position; the running underlying watcher follows the
    # book's number, and a position that had no stock-level watcher yet
    # gets one now. Never an exit, never an entry.
    if action == "STOPMOVE":
        if order.get("be"):
            _k2 = find_key(order)
            if BOOK is not None and BOOK.stop_to_breakeven(_k2):
                note("BE-STOP  %s — their call: breakeven stops. The resting "
                     "stop now sits AT the entry; scratch possible, loss "
                     "impossible." % sym)
                return True, ("stop moved to BREAKEVEN on %s — can't go "
                              "red from here" % sym)
            return False, ("no held %s position to set a breakeven stop on"
                           % sym)
        _lvl = order.get("their_stop")
        if not _lvl or BOOK is None:
            return False, "a stop move needs a level and a book"
        _k2 = find_key(order)
        _p2 = BOOK.info(_k2)
        if BOOK.is_hand_trade(_p2):
            # Their stock-level stop would arm a watcher that SELLS his
            # trade when the level prints. His trade, his stop. (9/2)
            return False, ("that %s is your own hand trade — a room's stop "
                           "level doesn't apply to it; noted, nothing done"
                           % sym)
        if not _p2 or _p2.get("state") != positions.FILLED:
            return False, ("no held %s position of theirs to move a stop "
                           "on — noted, nothing done" % sym)
        _had = bool(_p2.get("their_stop"))
        BOOK.set_their_stop(_k2, float(_lvl))
        note("UNDER-STOP %s: %s set their stop at %.2f on the STOCK — %s"
             % (sym, order.get("trader") or "the trader", float(_lvl),
                "the watcher follows it" if _had
                else "arming a stock watcher on it now"))
        if not _had:
            _ensure_underlying_stop_watch(dict(
                order, side=_p2.get("side"), strike=_p2.get("strike"),
                expiry=_p2.get("expiry"), live=bool(_p2.get("live"))))
        return True, ("their stop on %s is now %.2f on the stock — watched "
                      "on this PC" % (sym, float(_lvl)))

    # RETRACTION (8/26): "NOT READY YET REVISING" — pull the trader's
    # resting bids and kill their armed pullback hunts. Never touches a
    # FILLED position: a retraction cancels an entry, it doesn't exit one.
    if action == "RETRACT":
        _who = str(order.get("trader") or "")
        _pulled = BOOK.cancel_working_for(_who) if BOOK is not None else []
        _hunts = 0
        try:
            if _PULLBACK is not None:
                _hunts = _PULLBACK.cancel_for(_who)
        except Exception:                               # noqa: BLE001
            pass
        note("RETRACT  %s pulled their call — %s bid(s) cancelled%s"
             % (_who or "trader",
                ", ".join(_pulled) if _pulled else "no",
                (", %d hunt(s) stood down" % _hunts) if _hunts else ""))
        return True, ("retraction honoured — %s resting bid(s) pulled, %d "
                      "pullback hunt(s) cancelled. Held positions untouched."
                      % (len(_pulled), _hunts))

    # THE UBER RULE (8/25): one contract, one entry, whatever the path.
    # The pullback ARM pass is exempt — its real entry comes back through
    # here at the touch (sometimes seconds later) and must not be read as
    # its own echo; the watcher already refuses a duplicate arm.
    if action in ("OPEN", "ADD") \
            and str(order.get("entry_mode") or "") != "pullback":
        _ckey = "|".join(str(x) for x in (sym, order.get("side"),
                                          order.get("strike"),
                                          order.get("expiry")))
        _now = time.time()
        for _k in [k for k, t in list(_RECENT_CONTRACTS.items())
                   if _now - t > 60]:
            _RECENT_CONTRACTS.pop(_k, None)
        _t0 = _RECENT_CONTRACTS.get(_ckey)
        if _t0 and _now - _t0 < 20 and action == "OPEN":
            note("ECHO     OPEN %s refused — this exact contract was bought "
                 "%.0fs ago; the same call from another relay is an echo, "
                 "not a second trade" % (sym, _now - _t0))
            return False, ("that exact contract was entered %.0f seconds "
                           "ago — this copy of the call is an echo, nothing "
                           "was sent" % (_now - _t0))
        _RECENT_CONTRACTS[_ckey] = _now

    # THE POCKET (8/25, his call after the 2-year clock study: minutes
    # :45-:51 carry 27% more dollar-follow-through than the rest of the
    # hour). OFF by default — a popup switch. When ON, a SCALP entry
    # (non-swing option) outside minutes :43-:51 is refused with the clock
    # as the reason. Swings, futures, exits and adds-to-held all pass at
    # any minute — timing gates entries only, never protection.
    if action == "OPEN" and CFG.get("pocket_scalps_only")             and (order.get("kind") or "option") == "option"             and not order.get("swing"):
        try:
            import datetime as _dtp
            from zoneinfo import ZoneInfo as _ZI
            _mn = _dtp.datetime.now(_ZI("America/New_York")).minute
        except Exception:                               # noqa: BLE001
            _mn = None
        if _mn is not None and not (43 <= _mn <= 51):
            note("POCKET   OPEN %s held — it's :%02d and the pocket switch "
                 "is ON (scalps enter :43-:51 only)" % (sym, _mn))
            return False, ("pocket mode is ON: scalp entries only fire "
                           "minutes :43-:51 of each hour (it's :%02d). Flip "
                           "the switch off in the popup to trade any time."
                           % _mn)

    # SWINGS PAUSED (9/4, his call, right after the INTC 96C 9/18). A swing
    # is a different trade from the scalps this machine is built around: it
    # is held overnight, it runs a -25% stop so it can breathe, and a
    # 14-day contract costs several times a 0DTE for the same call. He asked
    # for a pause, so a swing is now REFUSED OUTRIGHT rather than entered
    # with a wide stop.
    #
    # What counts as a swing here is exactly what counts as one downstream,
    # decided the same two ways, so nothing can slip past this gate and then
    # get promoted after the money is spent:
    #   1. the call itself said swing, or
    #   2. the expiry is 14+ days out (the AUTO-SWING promotion below — that
    #      is how the INTC 9/18 100C got in at $405 off a $241 call).
    # A trade already OPEN is untouched: this gates NEW entries only, never
    # protection, never an exit, never an add to something already held.
    if (action == "OPEN" and CFG.get("swings_paused")
            and (order.get("kind") or "option") == "option"):
        _sw = bool(order.get("swing"))
        _swdte = None
        if not _sw:
            try:
                from webull_options import expiry_to_date as _e2d_s
                import datetime as _dts
                _swdte = (_dts.date.fromisoformat(
                    str(_e2d_s(order.get("expiry")))) - _dts.date.today()).days
                if _swdte >= 14:
                    _sw = True
            except Exception:                           # noqa: BLE001
                _swdte = None
        if _sw:
            _why = ("the call said swing" if order.get("swing")
                    else "%s is %d days out (14+ days is a swing here)"
                         % (order.get("expiry"), _swdte or 0))
            note("SWING-OFF %s refused — swing trades are PAUSED (%s). "
                 "Nothing was sent." % (sym, _why))
            return False, ("swing trades are paused — %s, so this one was "
                           "not entered. Scalps are trading normally; turn "
                           "swings back on in the popup." % _why)

    # Round-number pullback mode, per-room. Only OPENs on the managed symbols
    # are deferred to the watcher; anything else (futures, equities, unlisted
    # tickers) falls straight through to the normal instant path — that IS the
    # rule for them. The watcher enters (paper) when the stock touches the
    # level, then manages the exit off the underlying.
    if (action == "OPEN" and str(order.get("entry_mode") or "") == "pullback"
            and order.get("kind") not in ("future", "equity")
            and sym in _pullback.MANAGED):
        # NO ROUND-NUMBER ENTRIES BEFORE 10:00 ET (G, 9/17). 102 replayed
        # pullback entries: the 40 armed before 10:00 were 70% of the whole
        # loss (-$1,116, 2% win on the 10/10/10 ladder; -$724 on 5/3/5) and
        # lost on 14 of the 16 days that had any. SKIPPED, not converted to an
        # instant entry. pullback.no_entries_before in settings.json moves or
        # ("" / "off") removes it.
        _early = _pullback_too_early()
        if _early:
            note("PULLBACK skipped  %s — %s" % (sym, _early))
            return False, _early
        # Affordability is checked NOW, at arm time — not five minutes later
        # at the touch (his pick #3, 8/18: MSFT and TSLA both waited, touched
        # their level perfectly, then died on "$204 to spend"). If the money
        # isn't there, say so up front and never arm the watcher.
        try:
            _cli = WB_LIVE if order.get("live") else (WB_LIVE or WB)
            if (_cli is not None and order.get("limit")
                    and hasattr(_cli, "afford_check")):
                _cli.afford_check(float(order["limit"]),
                                  int(order.get("qty") or 1))
        except Exception as _e:                         # noqa: BLE001
            # Refused = the honest "can't afford it" sentence. Matched by
            # name because the class is imported further down this function.
            if _e.__class__.__name__ == "Refused":
                note("PULLBACK refused up front  %s — %s" % (sym, _e))
                return False, ("not arming the round-number wait: %s" % _e)
            # anything else (no quote, no client) -> arm anyway; the real
            # entry at the touch still runs the full checks
        # live flag rides through untouched (8/17, his call): RN wait spends
        # whatever the room's TESTING/LIVE toggle says, same as instant.
        okp, msgp = pullback_manager().start(order)
        note(("PULLBACK  " if okp else "PULLBACK refused  ") + msgp)
        return okp, msgp

    # The reverse math, before any mode branch, because it improves the order
    # in both. They posted the new average their add produced; the add itself
    # went off at new_avg*(n+1) - old_avg*n, and THAT is the price worth
    # bidding — it's where the contract actually just traded.
    if action == "ADD" and BOOK is not None and order.get("avg"):
        pos = BOOK.info(key)
        imp = implied_add_price(pos, order["avg"])
        if imp:
            order["limit"] = imp
            note("reverse math: their average moved to %.2f across %d fills, "
                 "so the add went off at ~%.2f — bidding that"
                 % (float(order["avg"]),
                    max(1, int((pos or {}).get("their_units") or 1)) + 1, imp))

    claimed = False
    if action == "CLOSE" and BOOK is not None:
        go, claimed, reply = plan_exit(order, key)
        if not go:
            # A futures CLOSE the book doesn't hold may still be a REAL
            # position at an armed prop broker (8/20: five NinjaTrader entries
            # went out while Webull had no cash, then every exit died right
            # here on "you're not in it"). Forward the close — NinjaTrader
            # gets CLOSEPOSITION (a no-op when flat), Topstep its own
            # closeContract — instead of stranding the prop position.
            _fb = CFG.get("futures_brokers") or {}
            _prop_on = any((_fb.get(_b) or {}).get("enabled")
                           for _b in ("ninjatrader", "topstep"))
            if order.get("kind") == "future" and _prop_on:
                note("EXIT     %s — not on the Webull book, but a prop broker "
                     "is armed; forwarding the close there" % sym)
                claimed = False
            else:
                note("EXIT     %s" % reply[1])
                return reply
    what = describe(order)

    # CALLER SWITCH (self-serve, 9/9): a trader G switched off in the popup
    # gets no entry from any room. Exits are never gated (entries-only rule).
    if action in ("OPEN", "ADD") and caller_key(order.get("trader")) in callers_off():
        note("REFUSED  %s  ->  %s is switched OFF in the popup's Callers tab. "
             "Nothing was sent." % (what, order.get("trader")))
        return False, ("%s is switched off in the Callers tab — nothing sent"
                       % order.get("trader"))

    # Whether THIS order is real money — the room's own toggle, not a global.
    live_order = bool(order.get("live")) and MODE != "webhook"
    # AN EXIT FOLLOWS THE POSITION, NOT THE CALLER (9/2). Every internal
    # watcher builds its own order dict, and one of them (the pullback's
    # stock-stop) carried the wrong live flag for weeks — a real position got
    # a paper exit and nothing was sent. The BOOK knows which account the
    # contracts actually sit in, so on a CLOSE or TRIM it wins over whatever
    # the caller passed. This can only ever turn an exit MORE real; it never
    # sends a live order for a paper position.
    if action in ("CLOSE", "TRIM") and not live_order and BOOK is not None \
            and MODE != "webhook":
        try:
            _hp = BOOK.info(key) or {}
            if _hp.get("live") and not _hp.get("paper"):
                note("EXIT-ROUTE %s — the book holds this one LIVE; sending "
                     "the exit to the real account, not paper"
                     % str(order.get("symbol", "")).upper())
                live_order = True
                order["live"] = True
        except Exception:                               # noqa: BLE001
            pass
    # Paper routes an ENTRY through Webull's SANDBOX for a real fill; it is NOT
    # real money, so the wallet still scores it. A LIVE order is never paper —
    # the two are mutually exclusive, which is what lets a live room and a test
    # room run at once: live -> real account, paper -> sandbox.
    paper = paper_on() and not live_order and MODE != "webhook"
    if paper:
        order["paper"] = True

    # TRIM — sell some, keep the rest. His call, reversed: trims now DO sell in a
    # LIVE room ("they trimmed 10% and it didn't fire on my broker — I want the
    # trim to trigger"). A room's trim is the take-profit, so it sells a contract
    # at the broker the moment they call it, and the runners ride on.
    if action == "TRIM":
        if BOOK is None:
            return False, "no book yet, nothing to trim"
        if BOOK.is_hand_trade(BOOK.info(key)):
            note("TRIM     %s — that's YOUR own trade; a room's trim can't "
                 "touch it. Nothing sent." % sym)
            return False, ("that %s is your own hand trade — rooms can't trim "
                           "it, so nothing was sent." % sym)
        st = BOOK.state_of(key)
        if st == positions.WORKING:
            return False, ("their trim landed while your bid on %s was still "
                           "resting — leaving it; their \"all out\" will pull "
                           "it if it never fills" % sym)
        held = BOOK.qty_of(key)
        if not held:
            return False, ("you're not in %s, so there was nothing to trim"
                           % sym)
        # The trim size is decided HERE, by what kind of trade it is — 3 of 5
        # on options, 1 at a time on futures (his trim / 2nd trim / runner
        # pattern) — not by whatever number the browser guessed.
        pos_k = BOOK.info(key) or {}
        fut = pos_k.get("kind") == "future" or order.get("kind") == "future"
        want = min(DRY_FUT_TRIM_QTY if fut else DRY_TRIM_QTY, held)
        got, how = exit_price(order, key)
        sold = BOOK.trim(key, want, got, "their trim" + how + " —")
        if not sold:
            return False, ("couldn't put a price on that trim (no quote, no "
                           "percentage), so nothing was sold — still holding "
                           "%d" % held)
        # BOOK.trim places the real sandbox sell for a paper position (paper is
        # no longer simulated), or the real sell for a live one; only a pure
        # dry-run book with no broker models it.
        # Extra accounts trim too (8/18) — each one sells from ITS holding,
        # sized to what IT owns, through its own book (so its resting stop
        # is handled the same way the main account's is).
        if live_order:
            for _x in WB_EXTRA:
                try:
                    _held = _x["book"].qty_of(key)
                    if _held > 0:
                        _s2 = _x["book"].trim(key, min(want, _held), got,
                                              "their trim" + how + " —")
                        if _s2:
                            note("TRIMMED  [%s] %s — sold %d"
                                 % (_x["name"], sym, _s2))
                except Exception as _e:                 # noqa: BLE001
                    note("ACCT %s trim ERROR %s -> %s"
                         % (_x["name"], sym, str(_e)[:120]))
        where = ("sandbox" if paper else ("LIVE" if live_order else "dry run"))
        return True, "%s — sold %d, holding the rest" % (where, sold)

    if paper and action in ("OPEN", "ADD"):
        # Paper uses the same test size as the dry book, so the two are
        # comparable — then it routes to Webull below for the real fill.
        if order.get("kind") == "future":
            order["qty"] = DRY_FUT_QTY
        elif order.get("kind") == "equity":
            px = float(order.get("limit") or 0)
            order["qty"] = max(1, int(round(DRY_EQ_USD / px))) if px else 100
        else:
            order["qty"] = int(order.get("qty")
                               or (DRY_ADD_QTY if action == "ADD"
                                   else DRY_ENTRY_QTY))
    if MODE == "webhook":
        pass          # falls through to the webhook branch below
    elif not live_order and not (paper and action in ("OPEN", "ADD", "CLOSE")):
        # THE IN-HOUSE SIM IS OFF — his word: "kill all the fake simulations,
        # from now on only Webull paper for options and futures." So a real
        # order with no sandbox behind it is REFUSED, never faked. (With the
        # sandbox connected this branch isn't reached; paper routes below.)
        if action in ("OPEN", "ADD", "CLOSE", "TRIM"):
            if claimed:
                BOOK.release(key)
            w = EXEC.get("webull") or {}
            has_key = bool(w.get("paper_app_key") and w.get("paper_app_secret"))
            # Paper execution switched OFF on purpose (8/12) is not a fault.
            # A test room simply has nowhere to send an order now — the
            # in-house sim was retired at his request and the sandbox is
            # deliberately not receiving trades. Say that plainly instead of
            # "reconnect and try again", which reads like something broke.
            if not w.get("paper_trading", False):
                note("TEST     %s  ->  test room, nothing sent (paper "
                     "execution is off)" % what)
                return False, ("%s is a TEST room and paper execution is off, "
                               "so nothing was sent. Flip this room to REAL in "
                               "the Channels tab if you want it to trade."
                               % (order.get("room") or "that room"))
            note("REFUSED  %s  ->  no Webull paper connection" % what)
            if has_key:
                return False, ("your Webull PAPER (sandbox) key is saved but not "
                               "connected right now — reconnect and try again. "
                               "The in-house sim is off, so nothing was faked. "
                               "(%s)" % (WB_ERROR or "sandbox unreachable"))
            return False, ("nothing was sent: connect your Webull PAPER "
                           "(sandbox) key in the popup. The in-house sim is off "
                           "— it's Webull paper only now, for options and "
                           "futures.")
        return True, "read and logged"

    if MODE == "webhook":
        url = EXEC.get("webhook_url", "")
        if not url:
            return False, "webhook mode is on but no webhook_url is set in settings.json"
        try:
            import requests
            r = requests.post(url, json=order,
                              headers=EXEC.get("headers", {}),
                              timeout=float(EXEC.get("timeout_seconds", 4)))
            ok = 200 <= r.status_code < 300
            note("%s  %s  ->  HTTP %s" % ("SENT" if ok else "REJECTED", what, r.status_code))
            return ok, "HTTP %s %s" % (r.status_code, r.text[:120])
        except Exception as e:
            note("FAILED  %s  ->  %s" % (what, e))
            return False, "the webhook didn't answer: %s" % e

    if live_order or (paper and action in ("OPEN", "ADD", "CLOSE")):
        # Route to the right connection: real account for a live order, sandbox
        # for a paper one. This is the money-safety fork — a live order can only
        # ever reach WB_LIVE. Paper entries AND exits both go to the sandbox now
        # (no in-house model for the exit).
        client = WB_LIVE if live_order else WB_PAPER
        if client is None:
            if live_order:
                return False, ("this room is LIVE but there's no real-money "
                               "Webull connection — add your live keys and "
                               "restart. Nothing was sent.")
            return False, ("can't reach the Webull sandbox to place this paper "
                           "order: %s" % (WB_ERROR or "unknown"))

        # Futures, real money. Two locks on this door: the futures switch in
        # settings (off until he flips it), and webull_futures itself, which
        # sizes at ONE contract and refuses loudly rather than guessing at an
        # endpoint. The first live futures order is a supervised event, not a
        # surprise.
        if order.get("kind") == "future" or \
                (BOOK is not None and (BOOK.info(key) or {}).get("kind") == "future"):
            if not futures_on():
                if claimed:
                    BOOK.release(key)
                note("FUTURES  %s refused — the switch is off" % what)
                return False, ("his futures call was read and logged, but the "
                               "futures switch is off. Flip it in the popup's "
                               "Settings once your Webull futures data "
                               "subscription is live.")
            # Where futures trade, his call: Webull, NinjaTrader, Topstep —
            # each an independent toggle, so an order fans out to all of them or
            # just one. futures_brokers holds it all; when it's unset we keep the
            # old rule (Webull unless a legacy prop is armed). Refusals are
            # always sentences, never silence.
            fb = CFG.get("futures_brokers") or {}
            armed_props = []
            if fb:
                use_webull = bool(fb.get("webull"))
                nt = fb.get("ninjatrader") or {}
                if nt.get("enabled"):
                    armed_props.append({"name": "NinjaTrader",
                        "platform": "ninjatrader",
                        "username": nt.get("account", ""),
                        "extra": nt.get("incoming_dir", ""),
                        # An ATM strategy TEMPLATE name (his ask, 8/19): set it
                        # and every entry is bracketed by NinjaTrader's own ATM
                        # engine (its stop + target), so an NT order is never
                        # naked. Made once in NT8 (Chart Trader/ATM > save a
                        # template) and named here. Blank = no NT-side stop.
                        "atm_template": nt.get("atm_template", ""),
                        "enabled": True})
                # Tradovate removed 9/4 — never carried an order in six
                # weeks. props.py has the note for putting it back.
                ts = fb.get("topstep") or {}
                if ts.get("enabled"):
                    armed_props.append({"name": "Topstep",
                        "platform": "projectx",
                        "username": ts.get("username", ""),
                        "password": ts.get("api_key", ""),
                        # "URL|ACCOUNTNAME" pins WHICH Topstep account trades
                        # (8/23: the XFA arrived; without the pin, accounts[0]
                        # could be the old locked combine).
                        "extra": (ts.get("base_url") or "https://api.topstepx.com")
                                 + (("|" + ts["account_name"])
                                    if ts.get("account_name") else ""),
                        # The account-safety knobs (8/17): start_balance arms
                        # the consistency lock (put the account size there,
                        # e.g. 50000), daily_loss_stop is his own tighter
                        # daily stop, consistency_pct defaults to Topstep's
                        # 50% (set 0.40 on the stricter payout path).
                        "start_balance": ts.get("start_balance"),
                        "daily_loss_stop": ts.get("daily_loss_stop"),
                        "consistency_pct": ts.get("consistency_pct"),
                        # Futures ratchet (8/22): server-side TRAILING stop on
                        # every Topstep entry; set trail=false for fixed stops.
                        "trail": ts.get("trail", True),
                        "enabled": True})
                # Any hand-added prop accounts still ride along when armed.
                armed_props += [p for p in (CFG.get("props") or [])
                                if p.get("enabled")]
            else:
                armed_props = [p for p in (CFG.get("props") or [])
                               if p.get("enabled")]
                use_webull = not armed_props        # legacy default

            results, any_sent, book_done = [], False, False

            # Webull leg first — it's the book-of-record when it's on.
            if use_webull:
                try:
                    import webull_futures
                    ok, msg = webull_futures.execute(
                        client, BOOK, order, key, note, claimed=claimed)
                    results.append(msg)
                    if ok:
                        any_sent, book_done = True, True
                except Exception as e:                  # noqa: BLE001
                    note("FUTURES  Webull ERROR %s -> %s" % (what, e))
                    results.append("Webull futures didn't take it: %s" % str(e)[:120])
                # Every extra Webull account fires the same futures order
                # (8/18), each into its own book. One account's refusal
                # (no cash, no subscription) never blocks the others.
                if live_order:
                    for _x in WB_EXTRA:
                        # subscription gates ENTRIES only — a close or trim on
                        # something already held always goes through
                        if order.get("action") in ("OPEN", "ADD") \
                                and not _extra_active(_x):
                            continue
                        # A login with no futures account can't take futures —
                        # skip quietly instead of logging the same routing
                        # error on every call (8/21, L's log noise).
                        if not getattr(_x["client"], "futures_account_id",
                                       None):
                            continue
                        try:
                            import webull_futures as _wf
                            _ok2, _msg2 = _wf.execute(
                                _x["client"], _x["book"], order, key, note)
                            results.append("[%s] %s" % (_x["name"], _msg2))
                            if _ok2:
                                any_sent = True
                        except Exception as _e:         # noqa: BLE001
                            note("FUTURES  [%s] ERROR %s -> %s"
                                 % (_x["name"], what, str(_e)[:120]))

            # NinjaTrader / Topstep legs — also send; they only touch the book
            # if Webull didn't already (so the position is never counted twice).
            if armed_props:
                import props as prop_mod
                sent, refused = prop_mod.execute_all(armed_props, order, note)
                # Refusals land in trades.log too (8/18): the extension's
                # log got reset and took every "why didn't Topstep fire?"
                # answer with it. Never again — the reason is written where
                # nothing can erase it.
                for _r in refused:
                    note("PROP-NO  %s" % str(_r)[:220])
                results += sent + refused
                if sent:
                    any_sent = True
                    if BOOK is not None and not book_done:
                        _book_futures(order, key, claimed=claimed)
                        book_done = True

            if not any_sent and claimed:
                BOOK.release(key)
            summary = "; ".join(r for r in results if r)
            if not any_sent and not summary:
                summary = ("no futures broker is turned on — pick Webull, "
                           "NinjaTrader or Topstep under 'Trade futures from'.")
            return any_sent, summary

        from webull_options import Refused
        qty = int(order.get("qty") or 1)
        # A futures root with a strike on it (Brett's "ES 768P", 8/20) is a
        # FUTURES OPTION — Webull's options endpoint can never take it, so it
        # died as a raw PARAM_ERR. Refuse it in words instead.
        if action in ("OPEN", "ADD") and order.get("strike") is not None \
                and str(order.get("symbol") or "").upper() in (
                    "ES", "NQ", "MES", "MNQ", "YM", "MYM", "RTY", "M2K",
                    "CL", "MCL", "GC", "MGC"):
            note("REFUSED  %s — that's an option on a FUTURES contract "
                 "(%s %sP/C); Webull's options API doesn't trade those. "
                 "Nothing was sent." % (what, order.get("symbol"),
                                        order.get("strike")))
            if claimed:
                BOOK.release(key)
            return False, ("that's a futures option (%s with a strike) — "
                           "Webull can't place those, so nothing was sent."
                           % order.get("symbol"))
        # NO-OTM rule (his call, 8/20) — an OTM strike snaps to the nearest
        # ATM/ITM one before anything is priced or sent. Runs here so instant
        # entries, the pullback's at-the-touch entry, AND every mirrored
        # extra account all buy the same qualifying contract.
        if action in ("OPEN", "ADD"):
            _t = _no_otm_translate(order, client)
            if _t:
                note(_t)
        # One-click bracket strategy forces ONE contract on every entry, no
        # matter what the alert or the browser said. Clamped here too (not just
        # in the extension) so real money can never size up by accident.
        if action in ("OPEN", "ADD") and (CFG.get("strategy") or {}).get("enabled"):
            qty = 1
        try:
            # ADD is a buy like any other — a second contract of something
            # you're already holding. The averaging decision was made upstream;
            # by the time it gets here it's just an order.
            if action in ("OPEN", "ADD"):
                # Linked entry+stop group on LIVE entries (his ask, 8/19):
                # the stop leg is born with the order, broker-side — no naked
                # moment, no watchdog scramble. Falls back to the plain order
                # by itself if Webull won't take the group.
                _brk = None
                if live_order and (CFG.get("execution", {}).get("webull", {})
                                   or {}).get("bracket_entries", True):
                    _brk = float((CFG.get("strategy") or {})
                                 .get("stop_loss_pct", 10))
                    # AUTO-SWING (8/25, the UBER lesson): an expiry 14+
                    # days out IS a swing whether or not the caller says the
                    # word — UBER 9/18 wicked out on a 25-cent stock move
                    # and reclaimed the level ten minutes later. Far-dated
                    # contracts get swing treatment by construction.
                    # The promotion (14+ days = swing) and, since 9/3, the
                    # DEMOTION that was missing. C 139P expiring in ONE day
                    # came in labelled "swing", so it got the wide -25% stop
                    # (1.24 off a 1.66 fill), never got near the +15% the
                    # ratchet needs to arm, and the stop took -$52. A
                    # contract that expires tomorrow cannot "breathe for
                    # weeks" — the whole reason a swing gets a loose stop.
                    # 2 days or less is a scalp no matter what the room
                    # called it, and it keeps the tight scalp stop.
                    try:
                        from webull_options import expiry_to_date
                        import datetime as _dt2
                        _ed = _dt2.date.fromisoformat(
                            str(expiry_to_date(order.get("expiry"))))
                        _dte = (_ed - _dt2.date.today()).days
                        if not order.get("swing") and _dte >= 14:
                            order["swing"] = True
                            note("SWING    %s — expiry %s is %d days out"
                                 ": treated as a swing (wide stop), no"
                                 " matter what the call said"
                                 % (order["symbol"], _ed.isoformat(), _dte))
                        elif order.get("swing") and _dte <= 2:
                            order["swing"] = False
                            order.pop("their_stop", None)
                            note("SCALP    %s — they called it a swing but it "
                                 "expires in %d day(s) (%s). A swing stop on a "
                                 "contract that dies tomorrow is just a bigger "
                                 "loss — keeping the tight scalp stop."
                                 % (order["symbol"], max(_dte, 0), _ed.isoformat()))
                    except Exception:                   # noqa: BLE001
                        pass
                    # SWING stops (his call, 8/24 — the HOOD lesson: a
                    # 3-week swing died in 3 minutes on a scalp's -10%).
                    # A swing with THEIR stock level runs on that level
                    # (the underlying watcher, armed in place()) and takes
                    # no premium stop; a swing without one gets a wide
                    # -25% so it can breathe. Scalps keep the -10%.
                    if order.get("swing"):
                        if order.get("their_stop"):
                            _brk = None
                            note("SWING    %s — no premium stop; running "
                                 "their stock level %g instead"
                                 % (order["symbol"],
                                    float(order["their_stop"])))
                        else:
                            _brk = 25.0
                            note("SWING    %s — wide -25%% stop (swing, no "
                                 "level given)" % order["symbol"])
                # Capture exact-contract quantity before the BUY. If Webull
                # later loses the order-status response, the account can prove
                # a fill only through a positive increase over this baseline.
                _account_before = None
                if live_order and BOOK is not None:
                    try:
                        # This must be a fresh read immediately before submit;
                        # an eight-second UI cache can predate another fill.
                        _rows_before = client.positions() or []
                        if getattr(client, "last_read_ok", False):
                            _account_before = BOOK.account_contract_position(
                                _rows_before, order)[0]
                    except Exception:                   # noqa: BLE001
                        _account_before = None
                ticket = client.buy(order["symbol"], order.get("side"),
                                    order.get("strike"), order.get("expiry"), qty,
                                    their_price=order.get("limit"),
                                    # "ask" only on pullback entries (8/17):
                                    # the discount was earned waiting for the
                                    # touch — at the trigger he wants IN.
                                    price_mode=order.get("price_mode"),
                                    bracket_stop_pct=_brk)
                if _brk and not ticket.get("stop_child"):
                    _cn = getattr(client, "_combo_no", "")
                    if _cn:
                        note("BRACKET  %s — Webull wouldn't take the linked "
                             "group (%s); entry went plain and the stop arms "
                             "on the fill, as before" % (order["symbol"], _cn))
                ticket["live"] = bool(live_order)   # real money?
                ticket["paper"] = bool(paper)       # or Webull's sim engine
                ticket["account_qty_before"] = _account_before
                # "ORDER IN", not "BOUGHT". Webull has accepted a resting bid;
                # nobody has sold you anything yet.
                note("ORDER IN %s" % ticket["what"])
                if BOOK is not None:
                    BOOK.entry_sent(order, ticket)
                    if action == "ADD" and order.get("avg"):
                        BOOK.their_add(key, order["avg"])
                # More accounts, same fire (8/18): every LIVE entry mirrors
                # 1:1 to each extra Webull account. Each account's own book
                # watches its own fill and arms its own stop — one account
                # refusing never stops the others.
                if live_order:
                    for _x in WB_EXTRA:
                        if not _extra_active(_x):
                            continue   # subscription off/expired: no NEW entries
                        try:
                            _extra_before = None
                            try:
                                _extra_rows = _x["client"].positions() or []
                                if getattr(_x["client"], "last_read_ok", False):
                                    _extra_before = _x["book"].account_contract_position(
                                        _extra_rows, order)[0]
                            except Exception:           # noqa: BLE001
                                _extra_before = None
                            _t2 = _x["client"].buy(
                                order["symbol"], order.get("side"),
                                order.get("strike"), order.get("expiry"), qty,
                                their_price=order.get("limit"),
                                price_mode=order.get("price_mode"),
                                bracket_stop_pct=_brk)
                            _t2["live"] = True
                            _t2["account_qty_before"] = _extra_before
                            note("ORDER IN [%s] %s" % (_x["name"], _t2["what"]))
                            _x["book"].entry_sent(order, _t2)
                            if action == "ADD" and order.get("avg"):
                                _x["book"].their_add(key, order["avg"])
                        except Exception as _e:         # noqa: BLE001
                            note("ACCT %s REFUSED %s -> %s"
                                 % (_x["name"], what, str(_e)[:140]))
                return True, entry_words(ticket)

            if action == "CLOSE":
                # "OUT HALF" / "all out" often carry no strike or expiry — the
                # position they mean is the one on the book. Backfill from it so
                # the sell knows which contract, instead of refusing with
                # "they didn't say which expiry". The book is the authority on
                # what's actually held.
                held_pos = (BOOK.info(key) or {}) if BOOK is not None else {}
                if not order.get("expiry") and held_pos.get("expiry"):
                    order["expiry"] = held_pos.get("expiry")
                if order.get("strike") in (None, "") and held_pos.get("strike") is not None:
                    order["strike"] = held_pos.get("strike")
                if not order.get("side") and held_pos.get("side"):
                    order["side"] = held_pos.get("side")
                # SELL WHAT IS HELD (9/2 evening). NO-OTM buys the first OTM
                # rung, not the strike they called (their IREN 42C -> our
                # 40C today), and swings often carry a different expiry than
                # the exit line names. Their "out IREN 42C" then tried to
                # sell a 42C nobody holds: 417, four retries, the held 40C
                # left standing with its stop pulled. The book resolved this
                # exit to THEIR position in this ticker; the contract on that
                # record is the one that leaves.
                try:
                    _hk = held_pos.get("strike")
                    if held_pos.get("state") == positions.FILLED \
                            and _hk is not None and order.get("strike") not in (None, "") \
                            and abs(float(_hk) - float(order.get("strike"))) > 0.001:
                        note("EXIT     %s — their %s was translated to your held "
                             "%s at entry; selling the %s you actually hold"
                             % (sym, order.get("strike"), _hk, _hk))
                        order["strike"] = _hk
                        if held_pos.get("expiry"):
                            order["expiry"] = held_pos.get("expiry")
                        if held_pos.get("side"):
                            order["side"] = held_pos.get("side")
                except (TypeError, ValueError):
                    pass
                # An exit reference so the sell never hinges on a live quote:
                # their posted %, the last bid the watchdog saw, or — failing
                # everything — the entry fill, so the exit records ~breakeven
                # rather than refusing. Getting out is the point.
                exref, _hownote = exit_price(order, key)
                if exref is None:
                    exref = held_pos.get("fill") or held_pos.get("their_price")
                # CONFIRMED, not just ACCEPTED (9/9, the Vero QQQ 716P
                # phantom-exit — HANDOFF 9/8 16:36). This used to call
                # BOOK._sell_retry() and book CLOSED the instant an order_id
                # came back, same mistake the watchdog's own stop-out path
                # made until the 9/3 TSLA 350P fix: acceptance is not a fill.
                # 9/8 10:15: the pullback's target sell was ACCEPTED at 1.28
                # (+20.8%, a real win) but never actually filled; the book
                # said CLOSED while the broker kept holding it, a stray
                # resting order then 417'd every real completion attempt for
                # ~7 minutes, and the position round-tripped to -34.9% while
                # nothing was protecting it — the book already believed it
                # was flat. _sell_confirmed is the SAME wait-for-FILLED +
                # one-reprice logic the watchdog's stop path already uses;
                # this just routes the room/pullback CLOSE path through the
                # same honest mechanism instead of a second, trusting one.
                try:
                    from occ import build as _occ_build
                    _occ = _occ_build(order["symbol"], order.get("expiry"),
                                      order.get("side"), order.get("strike"))
                except (ValueError, TypeError):
                    _occ = None     # _sell_confirmed only uses this for an
                                     # optional reprice-on-retry; None just
                                     # skips that, never blocks the sell.
                try:
                    _ok, _px = BOOK._sell_confirmed(
                        client, key, _occ, order["symbol"], order.get("side"),
                        order.get("strike"), order.get("expiry"), qty, exref)
                except Exception:                       # noqa: BLE001
                    # TWO sellers can collide on the same second — the room's
                    # close and the pullback's stock-stop did exactly that on
                    # SPY 769C (8/18, 11:10:18): the loser 417'd against a
                    # position the winner had already sold, the ERROR read
                    # like he was still holding, and the resting stop was
                    # gone. If the broker shows nothing left, this trade is
                    # DONE — record the close instead of erroring while flat.
                    if BOOK is not None and BOOK._gone_at_broker(
                            client, order["symbol"], order.get("side"),
                            order.get("strike")):
                        note("SOLD     %s — the other seller won the race "
                             "(their close and a stop collided); nothing "
                             "left to sell" % order["symbol"])
                        if claimed:
                            BOOK.finish(key, positions.CLOSED,
                                        "sold in a two-seller collision — "
                                        "the other order won",
                                        price=exref)
                        return True, ("already sold — a stop and their close "
                                      "collided and the first one won. You "
                                      "are FLAT on %s." % order["symbol"])
                    if claimed:
                        BOOK.release(key)   # never leave it "closing" and unprotected
                    raise
                if not _ok:
                    # Accepted but never FILLED, twice (repriced once) — the
                    # truth is you are still holding. Do NOT claim CLOSED;
                    # that lie is exactly what let the QQQ 716P ride
                    # unprotected. Hand the claim back (re-arms the stop
                    # _sell_confirmed's own attempts pulled) so the watchdog
                    # and the reconcile loop keep pursuing the real exit.
                    if claimed:
                        BOOK.release(key)
                    note("EXIT-RETRY %s — the sell was accepted but never "
                         "confirmed filled (tried twice, repriced once). "
                         "Still HOLDING, stop re-armed; the watchdog keeps "
                         "trying." % order["symbol"])
                    # M5 (12/6 audit): this used to return True, so the
                    # underlying-level watchers stood down after one
                    # failed attempt and only the wider premium stop was
                    # left. False + the UNCONFIRMED-CLOSE marker tells
                    # every watcher to stay armed and retry while the
                    # position is still FILLED.
                    return False, ("UNCONFIRMED-CLOSE: that close on %s "
                                   "couldn't be confirmed filled — still "
                                   "holding, stop is back in place, and "
                                   "the watchers stay armed and keep "
                                   "retrying." % order["symbol"])
                note("SOLD     %s — closed at %.2f" % (order["symbol"], float(_px)))
                # NAME THE REAL SELLER (9/10). Under ENTRIES ONLY the room
                # never sells; every CLOSE that reaches here is the bridge's
                # own pullback stock-stop/target or the underlying hard stop.
                # "sold on their call" made the ledger read exit_by "room
                # call" on the META 645P pullback target — a false STANDING
                # RULE alarm every autopilot run.
                _src = str(order.get("source") or "")
                _why_sold = ("pullback stock exit at %.2f" if _src == "pullback"
                             else "underlying hard stop at %.2f" if _src == "under-stop"
                             else "sold on their call at %.2f")
                if claimed:
                    BOOK.finish(key, positions.CLOSED,
                                _why_sold % float(_px),
                                price=float(_px))
                # msg feeds the two returns below (plain close, and the
                # reenter "sold + back in" combo) — 9/10: this was never
                # set on this path, so every plain CLOSE fill raised
                # "cannot access local variable 'msg'" right after the
                # sell (the META 645P exit hit it; the fill itself was
                # fine, only this trailing message construction failed).
                msg = "closed %s at %.2f" % (order["symbol"], float(_px))

                # Mirror the exit onto every extra account that actually
                # holds this trade (8/18). Each one sells through its OWN
                # book's CONFIRMED sell (9/9, same fix as the primary
                # account above — an accepted-not-filled mirror leg used to
                # book CLOSED here too), so its own resting stop is pulled
                # first; if its stop already sold it, that's recorded, not
                # an error.
                if live_order:
                    for _x in WB_EXTRA:
                        _xb, _xc = _x["book"], _x["client"]
                        try:
                            if _xb.qty_of(key) <= 0:
                                continue    # this account never got in
                            _ok2, _px2 = _xb._sell_confirmed(
                                _xc, key, _occ, order["symbol"], order.get("side"),
                                order.get("strike"), order.get("expiry"), qty,
                                exref)
                            if not _ok2:
                                _xb.release(key)
                                note("ACCT %s exit not confirmed filled on %s "
                                     "— still holding, stop re-armed, will "
                                     "keep retrying" % (_x["name"], order["symbol"]))
                                continue
                            note("SOLD     [%s] %s — closed at %.2f"
                                 % (_x["name"], order["symbol"], float(_px2)))
                            _xb.finish(key, positions.CLOSED,
                                       _why_sold % float(_px2),
                                       price=float(_px2))
                        except Exception as _e:         # noqa: BLE001
                            try:
                                if _xb._gone_at_broker(
                                        _xc, order["symbol"],
                                        order.get("side"), order.get("strike")):
                                    _xb.finish(key, positions.CLOSED,
                                               "sold in a two-seller collision "
                                               "— the other order won",
                                               price=exref)
                                    note("SOLD     [%s] %s — its own stop won "
                                         "the race" % (_x["name"],
                                                       order["symbol"]))
                                    continue
                            except Exception:           # noqa: BLE001
                                pass
                            note("ACCT %s exit ERROR %s -> %s — its stop is "
                                 "being re-armed"
                                 % (_x["name"], what, str(_e)[:120]))
                            try:
                                _xb.rearm_stop_after_failed_exit(key)
                            except Exception:           # noqa: BLE001
                                pass

                # "exited SPY, and back in @ 2.84" — they sold and bought the
                # same contract straight back. Both legs happen here rather
                # than as two round-trips from the browser, so the gap between
                # them is as small as it can be.
                if order.get("reenter"):
                    try:
                        back = client.buy(order["symbol"], order.get("side"),
                                          order.get("strike"), order.get("expiry"),
                                          qty,
                                          their_price=order.get("reenter_limit"))
                        note("ORDER IN %s   (back in)" % back["what"])
                        if BOOK is not None:
                            BOOK.entry_sent(order, back)
                        if live_order:
                            for _x in WB_EXTRA:
                                if not _extra_active(_x):
                                    continue
                                try:
                                    _b2 = _x["client"].buy(
                                        order["symbol"], order.get("side"),
                                        order.get("strike"),
                                        order.get("expiry"), qty,
                                        their_price=order.get("reenter_limit"))
                                    _b2["live"] = True
                                    note("ORDER IN [%s] %s   (back in)"
                                         % (_x["name"], _b2["what"]))
                                    _x["book"].entry_sent(order, _b2)
                                except Exception as _e:  # noqa: BLE001
                                    note("ACCT %s back-in REFUSED -> %s"
                                         % (_x["name"], str(_e)[:120]))
                        return True, msg + "  ||  " + entry_words(back)
                    except Refused as e:
                        # The sell already went through. Say so plainly, because
                        # "failed" here would read as if you were still holding.
                        note("SOLD but could NOT get back in: %s" % e)
                        return False, ("the exit went through, but getting back "
                                       "in did not: %s  You are FLAT on %s."
                                       % (e, order["symbol"]))
                return True, msg

            return False, "nothing to do for action '%s'" % order.get("action")

        except Refused as e:
            # Nothing was sent, so the position is exactly where it was. Hand it
            # back, or the stop that was watching it stays switched off.
            if claimed:
                BOOK.release(key)
            note("REFUSED  %s  ->  %s" % (what, e))
            return False, str(e)
        except Exception as e:                          # noqa: BLE001
            if claimed:
                BOOK.release(key)
            note("ERROR    %s  ->  %s" % (what, e))
            # A failed EXIT pulled the resting stop on its way in — if the
            # position survived, put the stop straight back (8/18: SPY 769C
            # sat 0DTE watchdog-only after a failed close). His pick #1.
            if action in ("CLOSE", "TRIM") and BOOK is not None:
                try:
                    BOOK.rearm_stop_after_failed_exit(key)
                except Exception:                       # noqa: BLE001
                    pass
            return False, ("something went wrong talking to Webull: %s. The "
                           "order may not have gone out — check the Webull app."
                           % str(e)[:160])

    return False, ("execution mode '%s' isn't a thing. Use dryrun, webull or "
                   "webhook." % MODE)


_BP = {"t": 0.0, "v": None}
_FBP = {"t": 0.0, "v": None}
# bridge.py imports `datetime` at module scope but NOT `re`, and `_dt_o` is a
# LOCAL alias inside another function. The first version of the clue reader
# below used both at module level — it compiled clean and would have raised
# NameError on the first dateless alert, i.e. exactly when it mattered.
# Imported here explicitly.
import re as _re_o                                       # noqa: E402
import datetime as _date_o                               # noqa: E402

_MONTHS = {"JANUARY": 1, "JAN": 1, "FEBRUARY": 2, "FEB": 2, "MARCH": 3,
           "MAR": 3, "APRIL": 4, "APR": 4, "MAY": 5, "JUNE": 6, "JUN": 6,
           "JULY": 7, "JUL": 7, "AUGUST": 8, "AUG": 8, "SEPTEMBER": 9,
           "SEPT": 9, "SEP": 9, "OCTOBER": 10, "OCT": 10, "NOVEMBER": 11,
           "NOV": 11, "DECEMBER": 12, "DEC": 12}

# "next week" the way people actually type it, typos and all — plus "NEXT FRI"
# / "NEXT FRIDAY" (9/10, TheArchitech: "$NVDA $225C/ and $230C NEXT FRI").
# Both land on the same date: next week's Friday. Weeklies expire Friday, so
# "next Friday" and "next week" name the same contract.
_RE_NEXT_WEEK = _re_o.compile(
    r"\bnext\s*(?:w[ek]{1,3}k?|week|fri(?:day)?)\b", _re_o.I)
# A month name standing on its own near a contract. NOT anchored loosely on
# purpose: "may" is also an ordinary English word ("this may run"), so the
# lowercase form is only accepted when it is clearly a date token.
_RE_MONTH = _re_o.compile(
    r"(?<![A-Za-z])(JANUARY|JAN|FEBRUARY|FEB|MARCH|MAR|APRIL|APR|MAY|JUNE|"
    r"JUN|JULY|JUL|AUGUST|AUG|SEPTEMBER|SEPT|SEP|OCTOBER|OCT|NOVEMBER|NOV|"
    r"DECEMBER|DEC)(?![A-Za-z])")


def _third_friday(year, month):
    d = _date_o.date(year, month, 1)
    d += _date_o.timedelta(days=(4 - d.weekday()) % 7)     # first Friday
    return d + _date_o.timedelta(days=14)                  # third Friday


def _expiry_from_clues(order):
    """Read the expiry the caller DID give, in words. -> (iso_date, why).

    Only the two shapes the parser does not already handle:

      "NEXT WEEK" / "next wk" / "NEXT WEK"  -> next week's Friday
      a bare MONTH NAME ("MAY SWING")       -> that month's monthly (3rd Fri)

    Deliberately conservative:
      * The month must be UPPERCASE, because "may" is an ordinary English
        word and "this may run to 5" is not an expiry. Rooms shout their
        months; prose does not.
      * A month already in the past this year rolls to next year, which is
        what "JAN" means when it is said in December.
      * Anything it cannot read confidently returns None and the caller
        falls through to the ticker default — or to a refusal. Reading a
        clue wrong is worse than not reading it.
    """
    raw = str(order.get("raw") or "")
    if not raw:
        return None
    today = _date_o.date.today()

    if _RE_NEXT_WEEK.search(raw):
        # This week's Friday, plus seven.
        fri = today + _date_o.timedelta(days=(4 - today.weekday()) % 7)
        return ((fri + _date_o.timedelta(days=7)).isoformat(), "NEXT WEEK")

    m = _RE_MONTH.search(raw)              # case-sensitive: shouted months
    if m:
        mon = _MONTHS[m.group(1).upper()]
        year = today.year if mon >= today.month else today.year + 1
        d = _third_friday(year, mon)
        if d <= today:                     # this month's monthly already went
            d = _third_friday(year + 1, mon)
        return (d.isoformat(), "the month %s" % m.group(1))
    return None


def _dateless_expiry(sym, order):
    """The expiry for a call that named a strike but NO date.
    -> (iso_date, one-line reason, {iso_date: ask})

    G's rule, 9/10: "if it doesn't have a date, it defaults to zero DTE." The
    old code could only obey that on a hard-coded list of ETFs and indices and
    assumed every single stock had FRIDAY WEEKLIES ONLY. That was already
    false: on 9/14 the same bot bought NVDA 210P expiring WEDNESDAY 9/16, and
    the room's dateless TSLA 357.5c at $1.42 — that day's 0DTE — was bought as
    the 9/18 weekly at $7.40. Mega-caps list Mon/Wed/Fri now.

    So the listing is ASKED, never assumed: one batched snapshot call names
    every plausible date at once and only the contracts that really exist come
    back (webull_options.listed_expiries, cached per contract per day). Today
    if today is listed; otherwise the nearest date that is. DAILY_EXPIRY_ROOTS
    survives as the fallback for when that lookup cannot answer at all — and
    the log says plainly that it fell back.
    """
    from webull_options import (weekly_expiry, DAILY_EXPIRY_ROOTS,
                                dateless_candidates)
    today = _date_o.date.today().isoformat()
    cands = dateless_candidates()
    asks, why_failed = {}, ""
    _q = WB or WB_LIVE
    try:
        if _q is None:
            raise RuntimeError("no Webull connection")
        asks = _q.listed_expiries(sym, order.get("strike"),
                                  order.get("side") or "CALL", cands) or {}
    except Exception as e:                              # noqa: BLE001
        asks, why_failed = {}, str(e)[:80]
    if asks:
        listed = [d for d in cands if d in asks]
        if today in asks:
            return (today,
                    "today (%s) IS a listed expiration for %s, so 0DTE it is"
                    % (today, sym), asks)
        if listed:
            return (listed[0],
                    "today is not a listed expiration for %s — nearest listed "
                    "is %s" % (sym, listed[0]), asks)
    if sym in DAILY_EXPIRY_ROOTS:
        return (today,
                "listing lookup failed (%s), fell back to the daily-expiry "
                "table: %s has same-day contracts, so TODAY (%s)"
                % (why_failed or "nothing listed came back", sym, today), {})
    fri = weekly_expiry()
    return (fri,
            "listing lookup failed (%s), fell back to Friday (%s)"
            % (why_failed or "nothing listed came back", fri), {})


def _price_sanity(sym, order, asks):
    """Their posted price is the tell that we resolved the WRONG contract.
    -> "" when it's fine, or the refusal line when it isn't.

    9/14: the room said TSLA $357.5c at $1.42 and the bot bought a contract
    asking $7.40 — five times the price — without once noticing. A caller's
    premium and the contract's ask are the same number on the same trade; when
    they are miles apart, the date is wrong, not the caller.

    Only ever runs on an expiry the BRIDGE inferred, and only when the caller
    actually posted a price — no price, no opinion. When another listed expiry
    does match their number, that one is taken; when none does, nothing is
    bought. Multipliers live in settings.json (execution.price_sanity).
    """
    try:
        theirs = float(order.get("limit") or 0)
    except (TypeError, ValueError):
        theirs = 0.0
    if theirs <= 0:
        return ""                      # no caller price: this gate is inert
    _ps = EXEC.get("price_sanity") or {}
    try:
        hi = float(_ps.get("max_ratio", 2.5))
        lo = float(_ps.get("min_ratio", 0.4))
    except (TypeError, ValueError):
        hi, lo = 2.5, 0.4
    _cp = str(order.get("side") or "")[:1].upper()
    exp = order.get("expiry")
    ask = (asks or {}).get(exp)
    try:
        ask = float(ask) if ask else None
    except (TypeError, ValueError):
        ask = None
    if ask is None or ask <= 0:
        return ""                      # nothing real to compare against

    def _ok(a):
        try:
            return a is not None and lo * theirs <= float(a) <= hi * theirs
        except (TypeError, ValueError):
            return False

    if _ok(ask):
        return ""
    # THE DROPPED DECIMAL (G, 9/17: "yes"). Skyy types "Qqq 713c at 112
    # target 200" and "716c … 105" — he means 1.12 and 1.05. 9/16 and 9/17
    # both refused a contract that was asking 1.15 / 0.91, and both calls
    # trimmed +15% / +50%. When the posted number is a whole number, is wildly
    # over the ask, and ONE HUNDREDTH of it lands inside the same sanity band
    # against the live ask, that is the price he meant. Anything else about
    # the order is untouched, and the rewrite is said out loud.
    if theirs >= 10 and abs(theirs - round(theirs)) < 1e-9 \
            and theirs > hi * ask:
        cents = round(theirs / 100.0, 2)
        if lo * cents <= ask <= hi * cents:
            note("PRICE    %s %s%s — the caller wrote %.0f; the contract asks "
                 "%.2f, so that is %.2f with the decimal dropped. Using %.2f."
                 % (sym, order.get("strike"), _cp, theirs, ask, cents, cents))
            order["limit"] = cents
            return ""
    for d in sorted(asks):
        if d == exp or not _ok(asks[d]):
            continue
        note("EXPIRY   %s %s%s %s asks %.2f against the caller's %.2f — %s "
             "asks %.2f, which is the trade they posted. Switching."
             % (sym, order.get("strike"), _cp, exp, ask, theirs, d,
                float(asks[d])))
        order["expiry"] = d
        return ""
    return ("REFUSED OPEN %s — %s%s %s asks %.2f but the caller said %.2f; no "
            "listed expiry matches, not buying the wrong contract"
            % (sym, order.get("strike"), _cp, exp, ask, theirs))


def _verify_listed(sym, order):
    """The contract the caller NAMED has to EXIST. -> "" or the refusal line.

    9/14 taught the DATELESS path to ask the listing instead of assuming it
    (_dateless_expiry). A date the caller SPELLED OUT skipped that check
    completely and was taken on faith. So a room posting "INTC 9/14 97C" — a
    MONDAY expiry on a stock that has no Monday expirations — sailed past every
    guard and died much later as an empty quote, which in the log is
    indistinguishable from a data hiccup. Nobody learns the room posted a
    contract that does not exist.

    Mon/Wed expirations exist on the nine Qualifying Securities (AAPL AMZN
    AVGO GOOGL META MSFT NVDA TSLA + IBIT, live 2026-01-26) and on nothing
    else, and that list is re-cut QUARTERLY on a $700B market-cap test. Which
    is the whole argument for asking the broker every time rather than keeping
    a table: the table is wrong the next time a name crosses the line, and it
    is wrong silently. MU sat at $1.04T on 9/14 and may or may not have been
    added in the Q3 re-cut — the broker knows, and we do not have to.

    ONE snapshot call for the one date the caller named, cached per contract
    per day by listed_expiries, so re-reads of the same alert are free. Only
    when that comes back EMPTY does it spend a second call on the rest of the
    week — and that second answer doubles as the THROTTLE GUARD: if no date at
    all answers, the problem is the data feed, not the contract, so the order
    goes through with a loud line. Refusing a real trade costs more than
    taking a bad one, and a 429 at 9:31 must never become a trading halt.

    Same reason it fails open on no connection, an unreadable date, or any
    exception: this is a guard, never a gate on the money path.

    Turn it off with execution.verify_listed = false in settings.json.
    """
    if order.get("_expiry_verified"):
        return ""               # the dateless path already asked, and paid
    if order.get("action") not in ("OPEN", "ADD"):
        return ""
    if (order.get("kind") or "option") == "future":
        return ""
    if not order.get("strike") or not order.get("expiry"):
        return ""
    if not EXEC.get("verify_listed", True):
        return ""
    _q = WB or WB_LIVE
    if _q is None:
        return ""
    try:
        from webull_options import expiry_to_date, dateless_candidates
        want = str(expiry_to_date(order.get("expiry")))
    except Exception:                                   # noqa: BLE001
        return ""
    side = order.get("side") or "CALL"
    guessed = bool(order.get("_expiry_guessed"))
    # A GUESSED date gets the siblings in the same call, because the caller's
    # own premium is the check on a guess (_price_sanity) and that check needs
    # something to switch TO. A date the caller typed gets one symbol.
    if guessed:
        cands = sorted(set(dateless_candidates()) | {want})
    else:
        cands = [want]
    try:
        asks = _q.listed_expiries(sym, order.get("strike"), side, cands) or {}
    except Exception as e:                              # noqa: BLE001
        note("LISTING  could not check %s %s (%s) — letting it through"
             % (sym, want, str(e)[:60]))
        return ""
    if want in asks:
        order["_expiry_verified"] = True
        return _price_sanity(sym, order, asks) if guessed else ""

    # Not listed — or the feed is down. One more call tells those apart.
    real = {}
    try:
        rest = [d for d in dateless_candidates() if d != want]
        if rest:
            real = _q.listed_expiries(sym, order.get("strike"),
                                      side, rest) or {}
    except Exception:                                   # noqa: BLE001
        real = {}
    if not real:
        note("LISTING  %s %s%s %s answered nothing and neither did any other "
             "date — that reads like the feed, not the contract. Letting it "
             "through." % (sym, order.get("strike"),
                           str(side)[:1].upper(), want))
        return ""
    return ("BAD-CONTRACT %s %s%s %s — the broker lists no such contract. "
            "Listed for that strike: %s. (%s said: %s) Nothing sent."
            % (sym, order.get("strike"), str(side)[:1].upper(), want,
               ", ".join(sorted(real)) or "nothing nearby",
               str(order.get("trader") or "the room")[:30],
               str(order.get("raw") or "")[:90].replace("\n", " ")))


_POS = {"t": 0.0, "v": []}
# Circuit breaker for the Webull FUTURES position read — see the comment at
# its call site. Three consecutive refusals and it stands down, doubling to
# five minutes, resetting the instant Webull answers.
_FUT_POS_BACKOFF = {"fails": 0, "until": 0.0}


def broker_positions():
    """The REAL open positions from Webull — BOTH accounts, each tagged live vs
    paper, so the popup shows a live MSFT and a sandbox MSFT for what they are
    instead of one confusing blob. Cached ~8s so a 4s poll doesn't hammer the
    broker. Empty list when there's no connection."""
    if WB is None:
        return []
    now = time.time()
    if now - _POS["t"] < 8:
        return _POS["v"]

    def _refresh():
        rows = []
        seen = set()
        _POS["ok_live"] = False
        try:
            # With paper execution off there is nothing of ours in the
            # sandbox, and polling it was 79% of all Webull traffic on 8/12
            # (7,209 calls of 9,111). Skip it unless paper is actually on.
            _accts = [(WB_LIVE, True)]
            if paper_on():
                _accts.append((WB_PAPER, False))
            for wb, is_live in _accts:
                if wb is None or id(wb) in seen or not hasattr(wb, "positions"):
                    continue
                seen.add(id(wb))
                try:
                    _pr = wb.positions() or []
                    for p in _pr:
                        d = dict(p)
                        d["live"] = is_live  # which Webull account it's in
                        rows.append(d)
                    # A SUCCESSFUL read that returns nothing is a real verdict:
                    # the account is FLAT. Without this flag, flat and
                    # unreachable looked identical and reconcile_gone refused
                    # to clear ghosts while he held nothing (8/31: the adopted
                    # SPY he'd sold at 11:20 haunted the book until 14:42).
                    #
                    # F02 (9/11 audit): positions() NEVER raises — it returns
                    # [] on a throttle exactly the same as it returns [] on a
                    # genuinely flat account, so this except branch could
                    # never fire and every read, throttled or not, was
                    # recorded as "verified flat". Read wb.last_read_ok
                    # instead of trusting the absence of an exception — it is
                    # set fresh inside positions() every call, True only when
                    # a broker response actually came back.
                    if is_live:
                        _POS["ok_live"] = bool(getattr(wb, "last_read_ok", False))
                        if not _POS["ok_live"]:
                            note("POS-READ live positions() got no broker "
                                 "response (throttled/unreachable) — NOT "
                                 "treated as a confirmed-flat account; the "
                                 "book keeps its last known state.")
                except Exception:                       # noqa: BLE001
                    if is_live:
                        _POS["ok_live"] = False
                # The FUTURES account is a separate Webull account, so it needs
                # its own call — without this his futures positions were
                # invisible everywhere (8/12). Always real money.
                # BACKOFF (9/7). This call is ungated and runs on every
                # reconcile. On the night of 9/6 it produced 363 of the 364
                # 429s in a nine-minute window — about 40 a minute, all of
                # them spent on the SAME 2-per-2s door that Order Detail and
                # Positions use to manage option stops. It is not caused by
                # futures being switched on: the log shows it 429ing on
                # Saturday with futures_enabled still False. It is simply
                # asked for constantly and refused constantly.
                #
                # A refused call is not free — it costs the request, the
                # round trip, and a slice of the shared budget. So: three
                # strikes and it backs off, doubling to five minutes, and
                # resets the moment it answers. If Webull holds no futures
                # for this account the call quietly stops being made at all,
                # which is the correct behaviour when futures live at
                # Topstep rather than at Webull.
                # IT BACKS OFF ON EMPTY, NOT ON AN EXCEPTION — because a 429
                # here never raises. `_try_calls` catches the throttle and
                # returns (None, why), so `futures_positions()` hands back a
                # plain [] and looks exactly like "no futures held". The
                # first version of this breaker watched for an exception and
                # therefore never fired once: 81 more 429s in two minutes.
                #
                # So: count consecutive EMPTY reads and stand down after
                # three. Capped at 60s, deliberately short — an empty answer
                # is ambiguous (throttled, or genuinely flat), and a real
                # Webull futures position must still be discovered inside a
                # minute. Any non-empty answer resets it instantly.
                _fb = _FUT_POS_BACKOFF
                if time.time() >= _fb["until"]:
                    _fut_rows = []
                    try:
                        _fut_rows = list(wb.futures_positions() or [])
                    except Exception:                   # noqa: BLE001
                        _fut_rows = []
                    for p in _fut_rows:
                        d = dict(p)
                        d["live"] = True
                        rows.append(d)
                    if _fut_rows:
                        _fb["fails"] = 0
                        _fb["until"] = 0.0
                    else:
                        _fb["fails"] += 1
                        if _fb["fails"] >= 3:
                            # CAP (9/10): 60 s while the bot may itself hold
                            # Webull futures; 300 s when futures_brokers.webull
                            # is off — then the only futures there could be
                            # his own, which the bot never manages, and the
                            # 60 s cap alone burned 187 of the day's 256
                            # throttles (9:55-14:20) on an account that was
                            # flat all day. bridge.log, 9/10.
                            _cap = 60.0 if (CFG.get("futures_brokers") or {}).get("webull") \
                                else 300.0
                            # exponent clamped: 2 ** (fails - 3) overflowed
                            # float() after ~1030 empty reads (a long flat
                            # run) and would have thrown out of the refresh.
                            _wait = min(_cap, 10.0 * (2 ** min(_fb["fails"] - 3, 10)))
                            _fb["until"] = time.time() + _wait
                            if _fb["fails"] == 3:
                                note("FUT-POS  Webull has returned no futures "
                                     "position 3 times running — asking every "
                                     "%.0fs instead of every sweep. It shares "
                                     "the 2-per-2s door with the reads your "
                                     "option stops need, and on 9/6 it burned "
                                     "363 of 364 throttles. Topstep futures "
                                     "are unaffected." % _wait)
            if not _POS.get("ok_live"):
                # Keep the last valid live option snapshot visible through an
                # outage. Fresh paper/futures rows can still update around it.
                prior_live = [dict(p) for p in (_POS.get("v") or [])
                              if p.get("live") and p.get("kind") != "future"]
                rows = prior_live + [p for p in rows
                                     if not (p.get("live")
                                             and p.get("kind") != "future")]
            _POS["t"], _POS["v"] = time.time(), rows
        finally:
            _POS["busy"] = False

    # Serve what we have and fetch fresh in the background — the popup's
    # poll must never sit inside a broker call (8/11: a network blip turned
    # that into a 4-minute hang and "couldn't reach the bridge"). Only the
    # very first call, with nothing cached yet, waits for the answer.
    if _POS.get("busy"):
        return _POS["v"]
    _POS["busy"] = True
    if _POS["t"] == 0:
        _refresh()
    else:
        threading.Thread(target=_refresh, daemon=True, name="refresh").start()
    return _POS["v"]


def real_buying_power():
    """The margin account's real buying power, or None when there's nothing
    honest to report. Cached ~30s on top of the SDK's own cache — the popup
    asks every few seconds and the broker doesn't need to hear about it."""
    if WB is None:
        return None
    now = time.time()
    if now - _BP["t"] < 30:
        return _BP["v"]

    def _refresh():
        try:
            v = WB.buying_power()
        except Exception:                               # noqa: BLE001
            v = None
        _BP["t"], _BP["v"] = time.time(), v
        _BP["busy"] = False

    if _BP.get("busy"):
        return _BP["v"]
    _BP["busy"] = True
    if _BP["t"] == 0:
        _refresh()
    else:
        threading.Thread(target=_refresh, daemon=True, name="refresh").start()
    return _BP["v"]


def real_futures_buying_power():
    """The FUTURES account's buying power, or None. Same 30s cache idea, so the
    popup can show margin and futures side by side without hammering Webull."""
    if WB is None:
        return None
    now = time.time()
    if now - _FBP["t"] < 30:
        return _FBP["v"]

    def _refresh():
        try:
            v = (WB.futures_buying_power()
                 if hasattr(WB, "futures_buying_power") else None)
        except Exception:                               # noqa: BLE001
            v = None
        _FBP["t"], _FBP["v"] = time.time(), v
        _FBP["busy"] = False

    if _FBP.get("busy"):
        return _FBP["v"]
    _FBP["busy"] = True
    if _FBP["t"] == 0:
        _refresh()
    else:
        threading.Thread(target=_refresh, daemon=True, name="refresh").start()
    return _FBP["v"]


class Handler(BaseHTTPRequestHandler):
    # F-S4 (12/6 ingestion audit): HTTP/1.1 keep-alive on the bridge
    # door. _reply always sends Content-Length, so connections can be
    # reused instead of paying a TCP handshake + thread spawn per
    # extension post (measured p99 10.9ms -> 0.57ms). The care it
    # requires: every request body must be fully consumed or the next
    # request on the connection parses garbage — do_POST pre-reads the
    # body once into a BytesIO every handler then reads from, do_GET
    # drains any body a GET improbably carries, and oversize bodies
    # close the connection outright. timeout reaps idle keep-alive
    # sockets; fetch reopens transparently.
    protocol_version = "HTTP/1.1"
    timeout = 30

    def setup(self):
        super().setup()
        # Keep-alive without NODELAY measured 41ms p50 on loopback:
        # _reply writes headers line-by-line on an unbuffered wfile,
        # and Nagle holds the small segments against the client's
        # delayed ACK. The extension's fetch pays the same tax.
        try:
            import socket as _sock
            self.request.setsockopt(_sock.IPPROTO_TCP,
                                    _sock.TCP_NODELAY, 1)
        except Exception:                               # noqa: BLE001
            pass

    def _reply(self, code, msg):
        body = msg.encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            # Reflect only extension origins. A normal website must never receive
            # permission to read or mutate the local trading bridge.
            origin = str(self.headers.get("Origin") or "")
            if origin.startswith("chrome-extension://"):
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Sniper-Token")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            # Browser probes are allowed to time out/close their socket. The
            # request is already over, so a server traceback adds only noise.
            return

    def _json(self, code, obj):
        self._reply(code, json.dumps(obj))

    def do_OPTIONS(self):
        self._reply(204, "")

    # SECOND MACHINE (9/9, G: "another account on a different computer for
    # other subs"). ONE bridge, ONE book: PC2 runs only Chrome + the extension
    # and sends here over the LAN. That is only allowed behind a shared secret
    # — an open order endpoint on the home network is not acceptable. Rules:
    #   * loopback callers may be the extension or a local no-Origin utility;
    #     browser pages carrying an http(s) Origin are refused;
    #   * any other address must send X-Sniper-Token == execution.bridge_token;
    #   * the server never binds off loopback without a token (see main).
    _AUTH_NOTED = set()

    def _authorized(self):
        try:
            ip = str(self.client_address[0])
        except Exception:                               # noqa: BLE001
            ip = "?"
        if ip in ("127.0.0.1", "::1", "localhost"):
            origin = str(self.headers.get("Origin") or "")
            return not origin or origin.startswith("chrome-extension://")
        want = str(EXEC.get("bridge_token") or "")
        got = str(self.headers.get("X-Sniper-Token") or "")
        import hmac as _hmac
        ok = bool(want) and _hmac.compare_digest(want, got)
        if not ok and ip not in Handler._AUTH_NOTED:
            Handler._AUTH_NOTED.add(ip)
            try:
                note("REFUSED  a %s from %s — no/bad X-Sniper-Token (second-PC "
                     "callers need execution.bridge_token)" % (self.command, ip))
            except Exception:                           # noqa: BLE001
                pass
        return ok

    def _status(self):
        reload_settings()
        keys_in = bool((EXEC.get("webull") or {}).get("app_key"))
        fut_gate = _wf_proof_by_symbol()
        fut_ready, fut_why = _wf_proof()
        return {"mode": "per-room",
                # READ ONLY (9/16): execution.mode == "webhook" forces
                # live_order False at the dispatch boundary. Rooms still
                # read and log; nothing reaches the broker.
                "read_only": MODE == "webhook",
                # PER-CHANNEL LISTS, SERVED TO THE EXTENSION (9/8). These live
                # in rooms.txt, but the extension's parser is what applies
                # them, and it reads its config from chrome.storage — which
                # never saw the bridge's files. So the two never agreed: a rule
                # was on for the BRIDGE while the reader still ignored it. The
                # bridge hands them over here and cfg() merges them, making
                # rooms.txt the single source of truth for both.
                "dot_date_channels": [str(x) for x in
                                      (CFG.get("dot_date_channels") or [])],
                "pivot_channels": {str(k): str(v) for k, v in
                                   (CFG.get("pivot_channels") or {}).items()},
                "read_only_channels": [str(x) for x in
                                       (CFG.get("read_only_channels") or [])],
                "default_symbol_channels": {str(k): str(v) for k, v in
                    (CFG.get("default_symbol_channels") or {}).items()},
                "entry_no_verb_channels": [str(x) for x in
                                           (CFG.get("entry_no_verb_channels") or [])],
                # No global live any more — rooms go live one by one in the
                # popup, and each ORDER carries its own flag.
                "live": False,
                "connected": WB is not None,
                "account": WB_ACCOUNT,
                # The futures account, auto-picked next to the margin one.
                "futures_account": getattr(WB, "futures_account_id", None)
                                   if WB is not None else None,
                # Prop accounts: names only, never credentials.
                "simulation": CFG.get("simulation", {}),
                # The one-click bracket strategy (1 contract, born stop +
                # ratchet ladder — the live numbers ride as ratchet_live
                # below), so the popup toggle can show its true state
                # after a reload.
                "strategy": CFG.get("strategy", {}),
                # The ladder AS IT RUNS — born from settings, arm/lock/step
                # from ratchet_tiers — so the popup paints the real numbers
                # instead of a sentence typed when they were different (it
                # still said -7.5% / +5% / +2% on 9/17 with 5/3/5 live).
                "ratchet_live": _ratchet_live(),
                # Where futures route (Webull/NinjaTrader/Topstep), so the
                # popup toggles show their true state after a reload. Passwords
                # are stripped — never send a credential back to a browser.
                "futures_brokers": _futures_brokers_safe(),
                # The futures entry gate: open only while
                # futures_protection_proof.json proves the live fill -> stop ->
                # verify -> cancel loop AND still matches webull_futures.py.
                # It is PER MICRO — MES and MNQ are proven separately — so the
                # popup gets the summary (ready only when BOTH are proven) plus
                # the per-symbol map, and every sentence here is the same one
                # the refusal returns.
                "webull_futures_entry_ready": fut_ready,
                "webull_futures_entry_reason": fut_why,
                "webull_futures_entry_by_symbol": fut_gate,
                # The SPY/QQQ -> MES/MNQ mirror switch, so the popup toggle
                # shows its true state after a reload. On/off and the map only.
                "index_mirror": {
                    "enabled": index_mirror.enabled(CFG),
                    "map": index_mirror.symbol_map(CFG),
                    "available": index_mirror.live_exit_ready(CFG),
                },
                # The entry-slack measurement switch, read-only here. No
                # popup control: there is nothing to click while activation
                # is blocked, and a control that cannot do anything is a
                # control that will one day be clicked by accident.
                "entry_slack": {
                    "pct": entry_slack.slack_pct(CFG),
                    "armed": entry_slack.armed(CFG)[0],
                    "available": entry_slack.live_ready(),
                },
                "paper": paper_on(),
                "paper_available": (WB is not None and getattr(WB, "paper", False)),
                # Why paper isn't running, in plain words (missing sandbox key).
                "paper_warning": getattr(WB, "paper_warning", "") if WB is not None else "",
                "paper_keys_in": bool((EXEC.get("webull") or {}).get("paper_app_key")),
                # AI reader on/off (never returns the key itself).
                # Always on when keyed (his call, 8/17) — and the checkmark
                # now means the key actually ANSWERED (probe_ai_key), not
                # just that a box was filled. False the moment Anthropic
                # says 401, whatever is pasted.
                "ai_enabled": bool((EXEC.get("ai_reader") or {}).get("api_key"))
                              and AI_KEY_OK is not False,
                "context_observer": {
                    "enabled": bool((CFG.get("context_observer") or {}).get("enabled")),
                    "paused": os.path.exists(os.path.join(HERE, "local-reader-measure", "AI-PAUSED")),
                    "models": (CFG.get("context_observer") or {}).get("models", {}),
                    "provider_order": (CFG.get("context_observer") or {}).get("provider_order", ["openai", "gemini"])},
                "ai_key_saved": bool((EXEC.get("ai_reader") or {}).get("api_key")),
                "ai_key_status": AI_KEY_STATUS,
                "ai_provider_keys_saved": {
                    provider: bool((CFG.get("ai_provider_keys") or {}).get(provider))
                    for provider in ("muse", "openai", "gemini", "perplexity")},
                "pocket_scalps_only": bool(CFG.get("pocket_scalps_only")),
                # Swings paused (9/4). Shown in the popup so the state is
                # never a guess — a silent gate that refuses trades is the
                # kind of thing that has to be VISIBLE.
                "swings_paused": bool(CFG.get("swings_paused")),
                # GREEKS FEED HEALTH (9/4). tastytrade silently drops an
                # account back to DELAYED data if it ever goes unfunded, and
                # a feed that quietly went stale is the kind of lie that has
                # to be visible instead of assumed. Surface it:
                # live True/False, the level tastytrade reports, and whether
                # events are actually arriving.
                "greeks": (GREEKS.status() if GREEKS is not None
                           else {"connected": False, "live": False,
                                 "level": None, "watching": 0,
                                 "with_greeks": 0, "events": 0}),
                "restart_check": (lambda _he=(BOOK.restart_exposure()
                                              if BOOK is not None
                                              else ([], []))
                                  : {"held": _he[0], "working": _he[1],
                                     "armed_pullbacks":
                                         (sorted(_PULLBACK._armed)
                                          if _PULLBACK is not None else [])})(),
                "props": [{"name": p.get("name"),
                           "platform": p.get("platform"),
                           "enabled": bool(p.get("enabled"))}
                          for p in (CFG.get("props") or [])],
                "error": WB_ERROR,
                "has_keys": keys_in,
                # Just the tail, so the popup can say "keys in, ...4859"
                # without the key itself ever going back to a browser.
                "key_tail": str((EXEC.get("webull") or {})
                               .get("app_key", ""))[-4:] if keys_in else "",
                # The real margin account's buying power, straight from Webull,
                # cached for half a minute because the popup asks every few
                # seconds and the broker doesn't need to hear from us that
                # often. None whenever there's nothing honest to say.
                "buying_power": real_buying_power(),
                "futures_buying_power": real_futures_buying_power(),
                # The futures switch, so the popup can show which side it's on.
                "futures": futures_on(),
                "stopped": os.path.exists(os.path.join(HERE, "STOP")) or
                           os.path.exists(os.path.join(HERE, "STOP.txt"))}

    def _flatten(self):
        """Close a REAL Webull position by symbol — the popup's one-click exit of
        a position the book may have lost track of (a restart). Local-only
        (127.0.0.1).

        H8 (12/6 audit): this used to call wb.flatten(sym), which returns
        after the FIRST symbol match and sells on acceptance — then book
        EVERY key in the symbol closed (live and paper alike), and on a
        broker error force_drop the book record of a position the broker
        still held. The panic button lied in both directions. Now it
        works per contract, on the account the ✕ belongs to (extras
        included): WORKING bids are pulled; FILLED contracts are claimed
        (which pulls the resting stop first), sold through the same
        _sell_confirmed the room-close path uses, and finished only on a
        confirmed fill; a book entry is dropped by force only when a
        FRESH broker read proves that exact contract flat. Broker rows
        with no book key — the lost-track case this button exists for —
        are sold confirmed per contract. A failed sell releases the
        claim (stop re-armed) and says so; nothing is booked closed that
        did not fill."""
        try:
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:                                   # noqa: BLE001
            return self._json(400, {"ok": False, "message": "unreadable"})
        sym = str(body.get("symbol") or "").upper()
        if not sym:
            return self._json(400, {"ok": False, "message": "no symbol"})
        # Close on the SAME account it lives in — a paper ✕ must not fire a real
        # order, and a live ✕ must not hit the sandbox. Falls back sensibly.
        want_live = bool(body.get("live"))
        wb = (WB_LIVE if want_live else WB_PAPER) or WB
        if wb is None or not hasattr(wb, "sell"):
            return self._json(200, {"ok": False,
                "message": "no Webull connection to close it — do it in the app."})

        def _side_word(v):
            return ("CALLS" if str(v or "").upper().startswith("C")
                    else "PUTS")

        def _same_contract(p, r):
            if str(r.get("symbol") or "").upper() != sym:
                return False
            if r.get("side") and p.get("side") \
                    and _side_word(r.get("side")) != _side_word(p.get("side")):
                return False
            try:
                if p.get("strike") is not None and r.get("strike") is not None \
                        and abs(float(p["strike"]) - float(r["strike"])) > 0.001:
                    return False
            except (TypeError, ValueError):
                pass
            if p.get("expiry") and r.get("expiry"):
                try:
                    from webull_options import expiry_to_date as _e2d
                    if _e2d(p.get("expiry")) != _e2d(r.get("expiry")):
                        return False
                except Exception:                       # noqa: BLE001
                    if str(p.get("expiry"))[:10] != str(r.get("expiry"))[:10]:
                        return False
            return True

        def _label(p):
            return "%s %s%s %s" % (
                sym, p.get("strike"),
                "C" if _side_word(p.get("side")) == "CALLS" else "P",
                p.get("expiry") or "")

        def _fresh_rows(client):
            try:
                rows = client.positions() or []
                return rows, bool(getattr(client, "last_read_ok", False))
            except Exception:                           # noqa: BLE001
                return [], False

        def _flatten_book(book, client, tag):
            """Per-contract flatten of one book+client. -> (done, failed,
            booked) where booked = the contracts this book accounted
            for, so broker rows outside it can be handled after."""
            done, failed, booked = [], [], []
            if book is None:
                return done, failed, booked
            rows, read_ok = _fresh_rows(client)
            keys = [(k, dict(p or {}))
                    for k, p in list(getattr(book, "_pos", {}).items())
                    if str((p or {}).get("symbol") or "").upper() == sym
                    and bool((p or {}).get("live")) == want_live]
            for k, p in keys:
                booked.append(p)
                st = p.get("state")
                if st == positions.WORKING:
                    try:
                        held = book.cancel_entry(k, "closed from the popup")
                    except Exception as e:              # noqa: BLE001
                        failed.append("%s%s: couldn't pull the resting "
                                      "bid (%s)" % (tag, _label(p),
                                                    str(e)[:80]))
                        continue
                    if not held:
                        done.append("%s%s bid pulled (never filled)"
                                    % (tag, _label(p)))
                        continue
                    p = book.info(k) or p
                    st = p.get("state")
                if st != positions.FILLED or int(p.get("qty") or 0) <= 0:
                    continue
                if p.get("kind") == "future":
                    # Futures exit through their own path (12/7 wiring):
                    # the broker protective stop IS the exit. The options
                    # machinery below reads the OPTIONS account, would
                    # call this contract flat, and book-close a position
                    # Webull still holds — stop and all.
                    try:
                        import webull_futures as _wf
                        ok, msg = _wf.execute(
                            client, book,
                            {"action": "CLOSE", "symbol": sym,
                             "direction": ("SHORT" if int(
                                 p.get("direction") or 1) < 0 else "LONG"),
                             "kind": "future", "live": want_live},
                            k, note, claimed=False)
                    except Exception as e:                  # noqa: BLE001
                        ok, msg = False, str(e)[:120]
                    (done if ok else failed).append(
                        "%s%s %s" % (tag, sym, msg))
                    continue
                qty = int(p.get("qty") or 0)
                bqty = (sum(int(r.get("qty") or 0) for r in rows
                            if _same_contract(p, r))
                        if read_ok else None)
                if read_ok and bqty == 0:
                    # Proven flat in THIS contract: the book may close.
                    # claim() first (it records a stop-fill itself when
                    # the stop won); force only this key when claim
                    # refuses a stuck closing flag.
                    if book.claim(k):
                        book.finish(k, positions.CLOSED,
                                    "closed from the popup — broker "
                                    "already flat in this contract",
                                    price=None)
                    else:
                        book.force_drop_key(
                            k, "closed from the popup — broker proven "
                               "flat in this contract")
                    done.append("%s%s already flat at Webull — book "
                                "cleared" % (tag, _label(p)))
                    continue
                if not book.claim(k):
                    now_st = book.state_of(k)
                    if now_st in (positions.CLOSED, positions.FAILED) \
                            or int(book.qty_of(k) or 0) <= 0:
                        done.append("%s%s already closed (its stop got "
                                    "there first)" % (tag, _label(p)))
                    else:
                        failed.append("%s%s is already being closed — "
                                      "left to that exit"
                                      % (tag, _label(p)))
                    continue
                try:
                    from occ import build as _occ_b
                    _occ = _occ_b(sym, p.get("expiry"), p.get("side"),
                                  p.get("strike"))
                except Exception:                       # noqa: BLE001
                    _occ = None
                ref = p.get("fill") or p.get("their_price")
                try:
                    _qb = getattr(book, "quotes", None)
                    if _qb is not None and _occ:
                        _a, _b, _r = _qb.get(_occ)
                        if _b:
                            ref = float(_b)
                except Exception:                       # noqa: BLE001
                    pass
                sell_qty = qty if bqty is None else (min(qty, bqty) or qty)
                try:
                    ok, px = book._sell_confirmed(
                        client, k, _occ, sym, p.get("side"),
                        p.get("strike"), p.get("expiry"), sell_qty, ref)
                except Exception as e:                  # noqa: BLE001
                    ok, px = False, None
                    failed.append("%s%s sell errored (%s) — still "
                                  "holding, stop re-armed"
                                  % (tag, _label(p), str(e)[:80]))
                if ok:
                    book.finish(k, positions.CLOSED,
                                "closed from the popup",
                                price=float(px) if px else None)
                    done.append("%s%s sold%s" % (
                        tag, _label(p),
                        (" at %.2f" % float(px)) if px else ""))
                else:
                    book.release(k)
                    if not any(_label(p) in f for f in failed):
                        failed.append("%s%s sell not confirmed filled — "
                                      "still holding, stop re-armed"
                                      % (tag, _label(p)))
            return done, failed, booked

        done, failed, booked = _flatten_book(BOOK, wb, "")
        if want_live:
            for _x in WB_EXTRA:
                _d, _f, _b = _flatten_book(_x["book"], _x["client"],
                                           "[%s] " % _x["name"])
                done += _d
                failed += _f
                booked += _b

        # Broker rows in this symbol that NO book accounted for — the
        # restart-lost-it case. Sell confirmed per contract; futures
        # rows are refused in words (the Webull close path is options
        # only), never silently skipped.
        rows, read_ok = _fresh_rows(wb)
        if read_ok:
            for r in rows:
                if str(r.get("symbol") or "").upper() != sym:
                    continue
                rq = int(r.get("qty") or 0)
                if rq <= 0:
                    continue
                if any(_same_contract(p, r) for p in booked):
                    continue
                if r.get("kind") == "future":
                    failed.append("%s is a futures position at Webull — "
                                  "close it in the broker app" % sym)
                    continue
                _rp = {"side": r.get("side"), "strike": r.get("strike"),
                       "expiry": r.get("expiry")}
                try:
                    _t = wb.sell(sym, r.get("side") or "CALLS",
                                 r.get("strike"), r.get("expiry"), rq,
                                 ref_price=r.get("last"))
                    _oid = _t.get("order_id") if isinstance(_t, dict) else None
                    _filled = False
                    _fpx = None
                    _deadline = time.time() + 25
                    _waits = [0.0, 0.5, 1.0, 2.0, 3.0]
                    _wi = 0
                    while _oid and time.time() < _deadline:
                        time.sleep(_waits[min(_wi, len(_waits) - 1)])
                        _wi += 1
                        _st2, _fq, _avg = wb.order_status(_oid)
                        if str(_st2 or "").lower().startswith("fill") \
                                or int(_fq or 0) >= rq:
                            _filled = True
                            _fpx = _avg
                            break
                        if str(_st2 or "").lower() in (
                                "dead", "cancelled", "canceled",
                                "rejected", "failed", "expired"):
                            break
                    if _filled:
                        done.append("%s x%d sold at Webull (wasn't on "
                                    "the book)%s" % (
                                        _label(_rp), rq,
                                        (" at %.2f" % float(_fpx))
                                        if _fpx else ""))
                    else:
                        if _oid:
                            try:
                                wb.cancel(_oid)
                            except Exception:           # noqa: BLE001
                                pass
                        failed.append("%s x%d at Webull: sell not "
                                      "confirmed filled — still "
                                      "holding there" % (_label(_rp), rq))
                except Exception as e:                  # noqa: BLE001
                    failed.append("%s at Webull: sell failed (%s)"
                                  % (_label(_rp), str(e)[:100]))

        _POS["t"] = 0.0                         # force the next /positions refetch
        parts = done + failed
        if not parts:
            msg = ("no open %s position to close%s" % (
                sym, "" if read_ok else
                " (and the broker read didn't answer, so nothing was "
                "dropped on a guess)"))
            note("FLATTEN  %s -> %s" % (sym, msg))
            return self._json(200, {"ok": bool(read_ok), "message": msg})
        msg = "; ".join(parts)
        note("FLATTEN  %s -> %s" % (sym, msg))
        return self._json(200, {"ok": not failed, "message": msg})

    def do_GET(self):
        # F-S4: a GET carrying a body (rare, but fetch can) must not
        # leave bytes unread on a kept-alive connection.
        try:
            _gn = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            _gn = 0
        if _gn > 0:
            try:
                if _gn > 1024 * 1024:
                    self.close_connection = True
                else:
                    self.rfile.read(_gn)
            except Exception:                           # noqa: BLE001
                self.close_connection = True
        # Report links are often viewed in Codex's browser, whose links cannot
        # force an external Chrome handoff. This narrow localhost-only route
        # needs no bridge token because clicked report links cannot attach it.
        src = re.fullmatch(r"/open-discord/(\d{17,20})/(\d{17,20})/(\d{17,20})",
                           urlparse(self.path).path)
        if src:
            if self.client_address[0] not in ("127.0.0.1", "::1"):
                return self._reply(403, "local requests only")
            ok, why = open_discord_source_in_chrome(*src.groups())
            return self._reply(200 if ok else 400,
                               "Discord source %s. You can close this page." % why)
        if not self._authorized():
            return self._json(403, {"ok": False, "error": "bad or missing X-Sniper-Token"})
        if self.path.startswith("/departments"):
            import shadow_reader
            return self._json(200, {"enabled": bool((CFG.get("departments") or {}).get("enabled")), "reader": shadow_reader.status()})
        if self.path.startswith("/mode"):
            return self._json(200, self._status())
        if self.path.startswith("/stream"):
            # Is the MQTT stock stream alive, what is it carrying, how fresh.
            try:
                st = getattr(WB, "stream", None)
                if st is None:
                    return self._json(200, {"ok": False, "why": "stream not attached"})
                out = st.status()
                out["ok"] = True
                qb = getattr(BOOK, "quotes", None)
                if qb is not None:
                    try:
                        out["option_bus"] = qb.status()
                        # one raw snapshot row, so "what fields does Webull
                        # give us" is a browser tab instead of a guess
                        with qb._lock:
                            _first = next(iter(qb._quotes.values()), None)
                        if _first:
                            out["sample_row"] = _first[2]
                    except Exception:                   # noqa: BLE001
                        pass
                return self._json(200, out)
            except Exception as _e:                     # noqa: BLE001
                return self._json(200, {"ok": False, "why": str(_e)[:120]})
        if self.path.startswith("/whopalive"):
            # How long since the whop-lane extension last checked in (9/10).
            # ago_sec is None until the first ping ever lands. _whop_loop.bat
            # polls this instead of guessing from the Chrome process list.
            at = _WHOP_ALIVE_AT[0]
            return self._json(200, {"ok": True,
                                    "ago_sec": (time.time() - at) if at else None})
        if self.path.startswith("/rooms"):
            # The one list of every room we have been to (extension/rooms.txt)
            # with its state — so "what is the sniper actually listening to"
            # is a one-second curl instead of a screen-share (audit ask,
            # 8/30). Read-only here; POST /rooms flips a state or its rules.
            try:
                rooms = read_rooms()
            except Exception as _e:                     # noqa: BLE001
                return self._json(200, {"ok": False, "why": str(_e)[:120]})
            return self._json(200, {"ok": True,
                                    "count": sum(1 for r in rooms if r["state"] == "on"),
                                    "total": len(rooms), "rooms": rooms})
        # ===== SELF-SERVE reads (test build 9/9) =====
        if self.path.startswith("/callers"):
            from caller_ledger import channel_accounts
            return self._json(200, {"ok": True, "callers": caller_stats(),
                                    "identities": channel_accounts(),
                                    "off": sorted(callers_off())})
        if self.path.startswith("/numbers"):
            return self._json(200, {"ok": True, "numbers": strategy_numbers()})
        if self.path.startswith("/needs"):
            return self._json(200, {"ok": True, "items": needs_you()})
        # /whopfeed endpoint removed 9/8 (dead whop-api reader deleted).
        if self.path.startswith("/exchoices"):
            # Every account behind an extra login's keys, with buying power —
            # the popup's ✏️ uses this so switching accounts is one click
            # (his ask, 8/21). Read-only probing; nothing is placed.
            # Cached 60s per login — each probe is a full login + balance
            # read per account, and hammering it is how Webull answered
            # 429 TOO_MANY_REQUESTS (8/21).
            q = parse_qs(urlparse(self.path).query)
            nm = str((q.get("name") or [""])[0]).strip()[:24]
            _cch = getattr(Handler, "_exch_cache", None)
            if _cch is None:
                _cch = Handler._exch_cache = {}
            _hit = _cch.get(nm)
            if _hit and time.time() - _hit[0] < 60:
                return self._json(200, {"ok": True, "choices": _hit[1],
                                        "cached": True})
            acc = next((a for a in (EXEC.get("webull_extra_accounts") or [])
                        if str(a.get("name") or "").strip()[:24] == nm), None)
            if not acc or not (acc.get("app_key") and acc.get("app_secret")):
                return self._json(200, {"ok": False, "why": "no such account"})
            try:
                import webull_options as _wo
                import copy as _cp
                rows = _wo.list_accounts(acc["app_key"], acc["app_secret"])
                cur = str(acc.get("account_id") or "")
                choices = []
                for r0 in rows:
                    if "FUTURES" in str(r0.get("kind") or "").upper():
                        continue        # options bot — futures rides the main
                    _bp = None
                    time.sleep(0.5)     # pace the probes — 429 protection
                    try:
                        c2 = _cp.deepcopy(CFG)
                        w2 = c2.setdefault("execution", {}).setdefault(
                            "webull", {})
                        w2["app_key"] = acc["app_key"]
                        w2["app_secret"] = acc["app_secret"]
                        w2["paper_trading"] = False
                        w2["account_id"] = r0["id"]
                        _c2 = _wo.WebullOptions(c2)
                        _c2.connect()
                        _bp = _c2.buying_power()
                    except Exception:                   # noqa: BLE001
                        pass
                    choices.append({"id": r0["id"], "kind": r0.get("kind"),
                                    "bp": (round(float(_bp), 0)
                                           if _bp is not None else None),
                                    "current": r0["id"] == cur})
                _cch[nm] = (time.time(), choices)
                return self._json(200, {"ok": True, "choices": choices})
            except Exception as e:                      # noqa: BLE001
                return self._json(200, {"ok": False, "why": str(e)[:160]})
        if self.path.startswith("/dgkey"):
            # The Deepgram key's PERMANENT home (his ask, 8/20: "put it once,
            # saved, always active"). The browser keeps a copy, but a profile
            # wipe or extension reinstall loses that — the extension asks
            # here and restores itself. Localhost-only, like everything.
            return self._json(200, {"key": (EXEC.get("voice") or {})
                                    .get("deepgram_key", "")})
        if self.path.startswith("/positions"):
            # The real Webull account positions, so the popup mirrors the broker.
            # LIVE OVERLAY (9/2, G: "huge delay in pnl at the popup"): Webull's
            # positions endpoint is cached 8s here and its own mark lags; the
            # quote bus sweeps every option we hold once a second. So the
            # popup's "now"/P&L is repainted from the freshest bus bid (or
            # the MQTT push for stocks) on every ask; the broker row is the
            # fallback when nothing fresh is in hand.
            rows = broker_positions()
            out = []
            for r in rows:
                d = dict(r)
                try:
                    live_px = None
                    if d.get("kind") == "option" and d.get("expiry") and d.get("strike"):
                        from webull_options import occ_symbol as _occ
                        occ = _occ(
                            d["symbol"], str(d["expiry"])[:10],
                            "CALL" if d.get("side") == "CALLS" else "PUT", d["strike"])
                        qb = getattr(BOOK, "quotes", None) if BOOK is not None else None
                        if qb is not None:
                            qb.watch(occ)
                            _a, _b, _row = qb.get(occ)
                            if _b:
                                live_px = float(_b)
                                # walk the 1/s quote forward on the tick stream
                                try:
                                    st = getattr(WB, "stream", None)
                                    _s0 = float(_row.get("_und_at_sweep") or 0)
                                    _dl = float(_row.get("delta") or 0)
                                    _gm = float(_row.get("gamma") or 0)
                                    _s1 = st.price(_row.get("_und_sym") or d["symbol"]) if st else None
                                    if _s0 and _s1 and _dl:
                                        _ds = float(_s1) - _s0
                                        _est = live_px + _dl * _ds + 0.5 * _gm * _ds * _ds
                                        if abs(_est - live_px) >= 0.005:
                                            live_px = max(0.01, round(_est, 2))
                                            d["est"] = True
                                        d["und_now"] = float(_s1)
                                except Exception:       # noqa: BLE001
                                    pass
                        mult = 100.0
                    elif d.get("kind") == "stock":
                        st = getattr(WB, "stream", None)
                        live_px = st.price(d["symbol"]) if st is not None else None
                        mult = 1.0
                    if live_px and d.get("fill"):
                        q = abs(int(d.get("qty") or 0)) or 1
                        d["last"] = live_px
                        d["pl"] = round((live_px - float(d["fill"])) * mult * q, 2)
                        d["pl_pct"] = round((live_px / float(d["fill"]) - 1.0) * 100, 1)
                        d["live_quote"] = True
                except Exception:                       # noqa: BLE001
                    pass
                out.append(d)
            return self._json(200, {"positions": out,
                                    "connected": WB is not None})
        if self.path.startswith("/fills"):
            # What actually happened to the orders the browser sent. It asks
            # with the id of the last thing it saw, so it only gets what's new.
            # The mode rides along so the extension always knows whether it's
            # in test or real without a second call — the trim and sizing
            # rules on its side hang off that answer.
            if BOOK is None:
                return self._json(200, {"positions": {}, "events": [],
                                        "seq": 0, "mode": MODE})
            since = parse_qs(urlparse(self.path).query).get("since", ["0"])[0]
            roll_day()
            BOOK.sweep()
            try:
                return self._json(200, dict(BOOK.snapshot(since), mode=MODE))
            except (TypeError, ValueError):
                return self._json(200, dict(BOOK.snapshot(0), mode=MODE))
        if self.path.startswith("/days"):
            # The dated files this bridge has been writing — one per trading
            # day. This is the backtesting shelf.
            try:
                names = sorted(n[:-5] for n in os.listdir(DAYS)
                               if n.endswith(".json"))
            except OSError:
                names = []
            return self._json(200, {"days": names})
        if self.path.startswith("/day"):
            # One previous day, whole. ?date=2026-07-29
            q = parse_qs(urlparse(self.path).query).get("date", [""])[0]
            safe = "".join(ch for ch in q if ch.isdigit() or ch == "-")
            path = os.path.join(DAYS, (safe or today_str()) + ".json")
            try:
                with open(path, encoding="utf-8") as f:
                    return self._json(200, json.load(f))
            except (OSError, ValueError):
                return self._json(200, {"date": safe, "table": [],
                                        "wallet": None,
                                        "missing": True})
        if self.path.startswith("/scoreboard"):
            # Every room's whole record, across every day file on disk.
            # This is his "stay with the best performers" chart: wins,
            # losses, net pretend dollars, days seen — per room, all time.
            rooms = {}
            try:
                for fn in sorted(os.listdir(DAYS)):
                    if not fn.endswith(".json"):
                        continue
                    try:
                        with open(os.path.join(DAYS, fn), encoding="utf-8") as f:
                            d = json.load(f)
                    except (OSError, ValueError):
                        continue
                    seen_rooms = set()
                    for tr in ((d.get("wallet") or {}).get("trades") or []):
                        r = tr.get("room") or "(before room tags)"
                        s = rooms.setdefault(r, {"w": 0, "l": 0, "pl": 0.0,
                                                 "days": 0})
                        if float(tr.get("pl") or 0) >= 0:
                            s["w"] += 1
                        else:
                            s["l"] += 1
                        s["pl"] += float(tr.get("pl") or 0)
                        seen_rooms.add(r)
                    for r in seen_rooms:
                        rooms[r]["days"] += 1
            except OSError:
                pass
            return self._json(200, {"rooms": rooms})
        if self.path.startswith("/build"):
            # Asked every half minute by the extension. Deliberately does not
            # touch settings or the broker — it's the cheapest call here.
            # 9/9 (G: "START HERE with no input from me"): the launcher drops
            # open-rooms.request; its token rides along here and the extension
            # opens every missing room ONCE for that token, then forgets it —
            # so a tab he closes by hand still stays closed.
            open_rooms = ""
            try:
                _p = os.path.join(HERE, "open-rooms.request")
                if os.path.exists(_p):
                    with open(_p, encoding="utf-8", errors="replace") as _f:
                        open_rooms = _f.read().strip()[:64]
            except OSError:
                pass
            return self._json(200, {"stamp": build_stamp(), "open_rooms": open_rooms})
        self._reply(200, "bridge is up, mode=%s" % MODE)

    def _set_mode(self):
        """RETIRED. The master switch is gone — rooms go live one at a time
        in the popup, and every order carries its own live flag. This answers
        politely so an old popup can't flip anything."""
        return self._json(200, dict(self._status(), ok=False,
            message="the master switch is retired — each room has its own "
                    "TESTING/LIVE toggle in the popup now"))

    def _mark(self):
        """What is this contract worth right now, and what is that to you.

        No order, no money, no side effects — it asks the broker for a quote and
        does the arithmetic against what you paid. It exists because a trim is
        the room telling you the trade is up 23%, and 23% of THEIR entry is not
        23% of yours. The only way to know what a trim was really worth is to
        look at the price at the moment they said it, which is what this does.
        """
        try:
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:                                   # noqa: BLE001
            return self._json(400, {"ok": False})
        sym = str(body.get("symbol", "")).upper()
        if BOOK is None or not sym:
            return self._json(200, {"ok": False})
        key = find_key({"trader": body.get("trader"), "symbol": sym})
        p = BOOK.info(key)
        if not p or not p.get("occ") or WB is None:
            return self._json(200, {"ok": False})
        try:
            _ask, bid, _row = WB.ask_bid(p["occ"])
        except Exception:                                   # noqa: BLE001
            return self._json(200, {"ok": False})
        if not bid:
            return self._json(200, {"ok": False})
        bid = float(bid)
        out = {"ok": True, "symbol": sym, "bid": round(bid, 2),
               "fill": p.get("fill"), "qty": p.get("qty") or 0}
        if p.get("fill"):
            paid = float(p["fill"])
            out["pct"] = round((bid - paid) / paid * 100.0, 1)
            out["pl"] = round((bid - paid) * 100 * int(p.get("qty") or 0), 2)
        return self._json(200, out)

    def _set_keys(self):
        """Webull keys, typed into the extension popup instead of a console.

        He asked for this by name — "if i have to enter the api keys in the
        extension to work thats better. i like to lean more to the UI side."
        The security shape is unchanged: the keys are POSTed once over
        127.0.0.1 (never leaves this machine), written straight into
        settings.json with owner-only permissions, and NOT kept anywhere in
        the browser — the popup forgets them the moment they're sent, and all
        it ever gets back is the last four characters.
        """
        try:
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:                                   # noqa: BLE001
            return self._json(400, {"ok": False, "message": "unreadable"})
        key = str(body.get("app_key", "")).strip()
        secret = str(body.get("app_secret", "")).strip()
        p_key = str(body.get("paper_app_key", "")).strip()
        p_secret = str(body.get("paper_app_secret", "")).strip()
        saving_live = bool(key and secret)
        saving_paper = bool(p_key and p_secret)
        if not saving_live and not saving_paper:
            return self._json(400, {"ok": False,
                                    "message": "give a key and secret — either "
                                               "your live pair or the paper pair"})
        path = os.path.join(HERE, "settings.json")
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            # No settings.json yet — a brand-new PC. Start from the example,
            # which is exactly what the old menu's install step did.
            try:
                with open(os.path.join(HERE, "settings.example.json"),
                          encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, ValueError):
                data = {}
        w = data.setdefault("execution", {}).setdefault("webull", {})
        # Save only what was actually sent, so a paper-only save keeps the live
        # keys and vice-versa.
        if saving_live:
            w["app_key"], w["app_secret"] = key, secret
        if saving_paper:
            w["paper_app_key"], w["paper_app_secret"] = p_key, p_secret
            # Paper is the test engine, so saving a sandbox key turns it ON —
            # overriding any leftover paper_trading:false from an old settings
            # file. He can still flip it off by hand later.
            w["paper_trading"] = bool(w.get("paper_trading", False))
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.chmod(path, 0o600)
        except OSError as e:
            return self._json(200, {"ok": False,
                                    "message": "couldn't save them: %s" % e})
        reload_settings()
        # Prove whatever was saved, straight away. The answer lands in the popup.
        msgs, ok_all = [], True
        have_paper = bool((EXEC.get("webull") or {}).get("paper_app_key")
                          and (EXEC.get("webull") or {}).get("paper_app_secret"))
        # Reconnect with the new settings. With a sandbox key present paper is
        # the default test engine, so this connects to the sandbox and the test
        # side is live on paper immediately — no extra toggle to flip.
        connect_broker(quiet=True)
        if saving_paper:
            ok_p, pmsg = prove_paper_keys()
            ok_all = ok_all and ok_p
            msgs.append(pmsg)
        if saving_live:
            if have_paper:
                # Paper owns the active connection now; the live keys wait until
                # a room is flipped REAL, so there's nothing to connect-test yet.
                msgs.append("Live keys saved — used when you flip a room REAL.")
            elif WB is not None:
                msgs.append("Live keys working — account %s." % WB_ACCOUNT)
            else:
                ok_all = False
                msgs.append("Live keys didn't connect: %s"
                            % (WB_ERROR or "unknown")[:120])
        note("KEYS     new Webull keys from the popup (%s%s) — %s"
             % ("live …%s " % key[-4:] if saving_live else "",
                "paper …%s" % p_key[-4:] if saving_paper else "",
                "ok" if ok_all else "problem"))
        return self._json(200, dict(self._status(), ok=ok_all,
                                    message=" ".join(msgs)))

    def _export_log(self):
        """The extension hands over one capture day's export and this files
        it in <folder>\\DS Logs (his ask, 8/18: "logs download here").

        ONE FILE PER WEEK PER LANE (9/15, his ask). Every export re-writes
        the whole retained backlog, and one file per ET day meant 9/13 was
        8.6 MB and 9/14 was 10 MB of overwhelmingly the same messages. The
        extension now posts `week` in the name and `day` alongside it; this
        appends that day's block under a "===== Mon Sep 14 2026 =====" header
        and REPLACES the block on a re-export, so a second header for one day
        can never stack. Anything the earlier days of that same file already
        hold is dropped here too, so a restarted extension that re-sends its
        whole backlog costs nothing. A post with no `day` (the room-history
        grab and its .json twin) is written whole, exactly as before.
        """
        try:
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:                                   # noqa: BLE001
            return self._json(400, {"ok": False, "why": "unreadable"})
        name = str(body.get("name") or "").strip()
        text = str(body.get("text") or "")
        # Filename hygiene: text/structured history stays .txt/.json inside
        # DS Logs — no path parts on ANY separator style, no surprises.
        name = name.replace("\\", "/").rsplit("/", 1)[-1]
        name = name.replace("..", "").strip() or "export.txt"
        if not name.lower().endswith((".txt", ".json")):
            name += ".txt"
        if not text:
            return self._json(400, {"ok": False, "why": "empty"})
        day = str(body.get("day") or "").strip()
        try:
            d = os.path.join(HERE, "DS Logs")
            os.makedirs(d, exist_ok=True)
            path = os.path.join(d, name)
            if day:
                import datetime as _dt

                import ds_logs
                when = _dt.datetime.strptime(day, "%Y-%m-%d").date()
                lane = str(body.get("lane") or "")

                def _read(p):
                    if not os.path.exists(p):
                        return ""
                    with open(p, encoding="utf-8", errors="replace") as f:
                        return f.read()
                # The export is cumulative; last week's file already holds
                # the backlog, so this week's blocks never re-hold it.
                prior = os.path.join(d, ds_logs.weekly_name(
                    when - _dt.timedelta(days=7), lane))
                text, _ = ds_logs.merge_day(
                    _read(path), when, text, lane, held=[_read(prior)])
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
            return self._json(200, {"ok": True, "saved": name})
        except (OSError, ValueError) as e:
            return self._json(200, {"ok": False, "why": str(e)[:120]})

    def _gateway_message(self):
        """One Discord message from the gateway reader (12/6 trial). All
        decisions live in gateway_intake(); this shell only moves bytes.
        The kill switch is inside the intake, first thing it checks."""
        try:
            n = int(self.headers.get("Content-Length", 0))
            if n < 1 or n > 65536:
                return self._json(400, {"ok": False, "why": "bad_size"})
            body = json.loads(self.rfile.read(n))
        except Exception:                                   # noqa: BLE001
            return self._json(400, {"ok": False, "why": "unreadable"})
        try:
            status, payload = gateway_intake(body)
        except Exception as exc:                            # noqa: BLE001
            note("GATEWAY  intake failed (%s) — the extension path is "
                 "unaffected" % str(exc)[:100])
            return self._json(200, {"ok": False, "why": "intake error"})
        return self._json(status, payload)

    def _gateway_heartbeat(self):
        try:
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(n) or b"{}") if n else {}
        except Exception:                                   # noqa: BLE001
            body = {}
        return self._json(200, _gw_heartbeat(body))

    def _shadow_read(self):
        """Queue a contextual AI measurement; never return a trading signal."""
        try:
            n = int(self.headers.get("Content-Length", 0))
            if n < 1 or n > 16384:
                return self._json(400, {"ok": False, "why": "bad_size"})
            body = json.loads(self.rfile.read(n))
            import shadow_reader
            result = shadow_reader.enqueue(body, CFG)
            return self._json(200, result)
        except Exception as exc:  # noqa: BLE001
            return self._json(200, {"ok": False, "why": str(exc)[:100]})

    def _ai_read(self):
        """READING intelligence for a message the regex parser gave up on.
        The extension only calls this on a miss. We hand the one message to
        Claude, validate its read against the literal text (anti-hallucination),
        and return a CLEAN canonical call for the extension to run back through
        the same parser + guards. We never trade here — we only read."""
        try:
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:                                   # noqa: BLE001
            return self._json(400, {"ok": False, "why": "unreadable"})
        text = str(body.get("text") or "").strip()
        if not text:
            return self._json(200, {"ok": False, "why": "no text"})
        # WHICH BRAIN READS THE MESSAGE (9/14) — any provider key, not "is
        # the Anthropic key saved": that key has been billing-blocked since
        # 9/13 and this lane logged 242 "no call - ai: HTTP 400" lines on
        # 9/14 while still reporting itself available. ai_reader picks
        # OpenAI, then Gemini, then Anthropic last. The core is shared with
        # the gateway intake (12/6) so both paths read with one brain.
        core = _ai_signal_core(text)
        if core.get("off"):
            return self._json(200, {"off": True,
                                    "why": core.get("why") or ""})
        read = core.get("raw_read") or core.get("read") or {}
        _by = str(read.get("_provider") or "?")
        _mdl = str(read.get("_model") or "")
        if not core.get("ok"):
            note("AI READ  no call — %s" % (core.get("why") or "")[:80])
            return self._json(200, {"ok": False, "why": core.get("why")})
        canon = core["canonical"]
        cleaned = core["read"]
        _cost = read.get("_cost_usd")
        note("AI READ  [via %s%s%s]  '%s'  ->  %s"
             % (_by, (" " + _mdl) if _mdl else "",
                (" $%.4f" % _cost) if _cost is not None else "",
                text[:50], canon))
        return self._json(200, {"ok": True, "canonical": canon,
                                "read": cleaned,
                                "confidence": cleaned.get("confidence", 0)})

    def _tape_reads(self):
        """THE READER TAPE — the extension posts every finalized voice line
        here with what the parser made of it. See tape_read()."""
        try:
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:                                   # noqa: BLE001
            return self._json(400, {"ok": False})
        tape_read(str(body.get("kind") or "voice"), body.get("room"),
                  body.get("speaker"), body.get("heard"),
                  action=body.get("action") or "", symbol=body.get("symbol") or "",
                  strike=body.get("strike"), side=body.get("side") or "",
                  extra=("" if body.get("action") else str(body.get("why") or "")[:60]))
        return self._json(200, {"ok": True})

    def _ai_read_image(self):
        """SCREENSHOT reading (his ask, 8/19): some rooms post the call as an
        image. Same brain, same guards as _ai_read — the model reads the picture
        and TRANSCRIBES the trade text it sees; that transcription (plus any
        caption) is what the literal-match guard validates against, so a chart
        with no order, or an invented ticker, is refused exactly like a bad
        typed read. We never trade here; we hand a clean call back to the
        extension, which runs it through the real parser + every guard."""
        try:
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:                                   # noqa: BLE001
            return self._json(400, {"ok": False, "why": "unreadable"})
        images = body.get("images") or []
        caption = str(body.get("text") or "").strip()
        if not images:
            return self._json(200, {"ok": False, "why": "no image"})
        # SAME PICTURE, SAME ANSWER (9/2): the Whop 2K room re-sent one
        # image post every ~6 minutes all day — 36 vision calls for one
        # screenshot. Hash the images (+caption); a repeat within 24h gets
        # yesterday's verdict back without asking the model again.
        try:
            import hashlib
            _h = hashlib.sha1((json.dumps(images, sort_keys=True) + "|" + caption)
                              .encode("utf-8", "replace")).hexdigest()
            _now = time.time()
            for _k in [k for k, v in list(_IMG_SEEN.items()) if _now - v[0] > 86400]:
                _IMG_SEEN.pop(_k, None)
            _prev = _IMG_SEEN.get(_h)
            if _prev is not None:
                return self._json(200, _prev[1])
        except Exception:                                   # noqa: BLE001
            _h = None
        # WHICH BRAIN READS THE PICTURE (9/14): any vision provider key —
        # ai_reader picks OpenAI, then Gemini, then Anthropic last. The
        # core (read_image + judge against the image's OWN transcribed
        # words, never an empty string) is shared with the gateway
        # intake (12/6); the hash dedupe above and the tape lines below
        # stay this handler's.
        core = _ai_image_core(images, caption)
        if core.get("off"):
            return self._json(200, {"off": True,
                                    "why": core.get("why") or ""})
        read = core.get("raw_read") or core.get("read") or {}
        seen = str(core.get("seen") or "")
        if not core.get("ok"):
            why = core.get("why")
            if why == "no read":
                note("IMG READ no read")
                return self._json(200, {"ok": False, "why": "no read"})
            if read.get("_error"):
                note("IMG READ couldn't read the image (%s)" % read["_error"])
                tape_read("vision", "screenshot", "", caption or "(image)",
                          extra="FAILED: " + str(read["_error"])[:70])
                return self._json(200, {"ok": False, "why": read["_error"]})
            note("IMG READ no call — %s" % (why or "")[:80])
            tape_read("vision", "screenshot", "", seen or caption or "(image)",
                      extra=(why or "no call")[:80])
            _out = {"ok": False, "why": why}
            if _h:
                _IMG_SEEN[_h] = (time.time(), _out)
            return self._json(200, _out)
        canon = core["canonical"]
        cleaned = core["read"]
        _by = str(read.get("_provider") or "?")
        _mdl = str(read.get("_model") or "")
        _cost = read.get("_cost_usd")
        note("IMG READ  [screenshot via %s%s%s]  ->  %s   (saw: '%s')"
             % (_by, (" " + _mdl) if _mdl else "",
                (" $%.4f" % _cost) if _cost is not None else "",
                canon, seen[:60]))
        tape_read("vision", "screenshot", "", seen or caption or "(image)",
                  action=str(cleaned.get("action") or ""),
                  symbol=str(cleaned.get("ticker") or cleaned.get("symbol") or ""),
                  strike=cleaned.get("strike"), side=str(cleaned.get("side") or ""),
                  extra="%d%% -> %s" % (round(100 * float(cleaned.get("confidence") or 0)), canon))
        _out = {"ok": True, "canonical": canon,
                "read": cleaned, "seen_text": seen,
                "confidence": cleaned.get("confidence", 0)}
        if _h:
            _IMG_SEEN[_h] = (time.time(), _out)
        return self._json(200, _out)

    def _self_update(self):
        """Pull the latest build from GitHub and restart the bridge onto it —
        this is the popup's Update button, so he never has to open START HERE
        for an update again. Local-only (the server binds 127.0.0.1). Keys, day
        files and logs are gitignored, so the hard reset never touches them.

        M12 (12/6 audit): this used to hard-reset over any uncommitted
        local edits and re-exec 1.2s later with no dispatch-gate hold, no
        in-flight check and no compile verification — an order mid-flight
        at exec time could be sent-but-unbooked, and a local build newer
        than GitHub could be silently wiped. Now: uncommitted tracked
        changes refuse the update outright; the new tree is py_compiled
        before anything restarts (a bad build rolls back to the old
        HEAD); and the restart goes through the same safe window the
        code-watch loop uses — dispatch gate held, exposure re-checked
        under it, deferring to code-watch when something is in flight.

        If the pull fails, nothing restarts and the reason goes back to the
        popup. If the pull works but the re-exec somehow doesn't, the new files
        are already on disk, so the next normal restart (START HERE / the 9:25
        alarm) picks them up — no worse off than before."""
        import subprocess
        try:
            old = subprocess.run(["git", "rev-parse", "HEAD"], cwd=HERE,
                                 capture_output=True, text=True, timeout=20)
            dirty = subprocess.run(
                ["git", "status", "--porcelain", "--untracked-files=no"],
                cwd=HERE, capture_output=True, text=True, timeout=30)
            _dirty_lines = [ln for ln in (dirty.stdout or "").splitlines()
                            if ln.strip()]
            if _dirty_lines:
                return self._json(200, {"ok": False,
                    "message": "update refused: this PC has %d uncommitted "
                               "local change(s) (%s) and updating would "
                               "wipe them. Commit or stash them first, "
                               "then update."
                               % (len(_dirty_lines),
                                  ", ".join(ln[3:] for ln in _dirty_lines[:3]))})
            fetch = subprocess.run(["git", "fetch", "origin", "main"], cwd=HERE,
                                   capture_output=True, text=True, timeout=90)
            if fetch.returncode != 0:
                return self._json(200, {"ok": False,
                    "message": "couldn't reach GitHub: %s"
                               % (fetch.stderr or fetch.stdout or "")[:150]})
            reset = subprocess.run(["git", "reset", "--hard", "origin/main"],
                                   cwd=HERE, capture_output=True, text=True,
                                   timeout=60)
            if reset.returncode != 0:
                return self._json(200, {"ok": False,
                    "message": "downloaded it, but couldn't apply it: %s"
                               % (reset.stderr or "")[:150]})
            new = subprocess.run(["git", "rev-parse", "HEAD"], cwd=HERE,
                                 capture_output=True, text=True, timeout=20)
        except FileNotFoundError:
            return self._json(200, {"ok": False,
                "message": "git isn't installed on this PC, so the popup can't "
                           "self-update. Double-click START HERE once instead."})
        except Exception as e:                              # noqa: BLE001
            return self._json(200, {"ok": False,
                                    "message": "update failed: %s" % str(e)[:150]})

        if old.stdout.strip() == new.stdout.strip():
            return self._json(200, {"ok": True,
                "message": "already on the latest — nothing to update."})

        # Compile-verify the new tree BEFORE any restart; a build that
        # doesn't compile rolls back to the old HEAD and nothing moves.
        try:
            import py_compile as _pyc
            _changed = subprocess.run(
                ["git", "diff", "--name-only",
                 old.stdout.strip(), new.stdout.strip(), "--", "*.py"],
                cwd=HERE, capture_output=True, text=True, timeout=30)
            for _fn in [ln.strip() for ln in (_changed.stdout or "").splitlines()
                        if ln.strip()]:
                _pyc.compile(os.path.join(HERE, _fn), doraise=True)
        except Exception as e:                              # noqa: BLE001
            try:
                subprocess.run(["git", "reset", "--hard", old.stdout.strip()],
                               cwd=HERE, capture_output=True, text=True,
                               timeout=60)
            except Exception:                               # noqa: BLE001
                pass
            return self._json(200, {"ok": False,
                "message": "the new build doesn't compile (%s) — rolled "
                           "back, still on the old version. Nothing "
                           "restarted." % str(e)[:150]})

        # Reply FIRST, then restart through the code-watch safe window:
        # hold the dispatch gate so no order can slip into the shutdown
        # gap, re-check exposure under it, and defer to the code-watch
        # loop (which restarts at the next safe window on the mtime
        # change) when something is in flight.
        def _restart():
            time.sleep(1.2)
            _DISPATCH_GATE.acquire()
            try:
                try:
                    _h, _w = (BOOK.restart_exposure()
                              if BOOK is not None else ([], []))
                    _armed = bool(_PULLBACK is not None and _PULLBACK._armed)
                except Exception:                           # noqa: BLE001
                    _w, _armed = ["?"], True
                if _w or _armed:
                    _DISPATCH_GATE.release()
                    note("SELF-UPDATE new build ready — orders in flight, "
                         "so the restart waits for the code-watch safe "
                         "window instead of cutting across them.")
                    return
                try:
                    save_day()
                except Exception:                           # noqa: BLE001
                    pass
                _restart_onto_disk()
            except Exception as e:                          # noqa: BLE001
                try:
                    _DISPATCH_GATE.release()
                except Exception:                           # noqa: BLE001
                    pass
                note("self-update: restart failed, staying on old code (%s). "
                     "The new files are on disk for the next START HERE." % e)
        threading.Thread(target=_restart, daemon=True, name="restart").start()
        note("SELF-UPDATE pulled %s..%s — compile-checked, restarting "
             "through the safe window"
             % (old.stdout.strip()[:7], new.stdout.strip()[:7]))
        return self._json(200, {"ok": True,
            "message": "Update downloaded and compile-checked — restarting "
                       "the bridge now if nothing is in flight, otherwise "
                       "at the next safe window. Give it ~10 seconds, "
                       "then you're on the new version."})

    def _set_config(self):
        """The futures switch, flipped from the popup. One field, written to
        settings.json so it survives restarts, effective immediately."""
        try:
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:                                   # noqa: BLE001
            return self._json(400, {"ok": False, "message": "unreadable"})
        _known = ("futures_enabled", "simulation", "paper_trading",
                  "ai_enabled", "ai_api_key", "ai_model", "ai_provider_keys", "strategy",
                  "futures_brokers", "webull_extra_accounts", "deepgram_key", "pocket_scalps_only",
                  "swings_paused", "index_mirror", "entry_slack_pct")
        if not any(k in body for k in _known):
            return self._json(400, {"ok": False, "message": "nothing to set"})
        path = os.path.join(HERE, "settings.json")
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        if "ai_provider_keys" in body:
            incoming = body["ai_provider_keys"]
            providers = {"muse", "openai", "gemini", "perplexity"}
            if (not isinstance(incoming, dict) or not incoming
                    or any(k not in providers or not isinstance(v, str)
                           or not v.strip() or len(v) > 4096
                           for k, v in incoming.items())):
                return self._json(400, {"ok": False, "message": "Invalid provider key fields"})
            # Storage only: saving credentials does not enable a provider or call it.
            saved = data.setdefault("ai_provider_keys", {})
            for provider, key in incoming.items():
                saved[provider] = key.strip()
        want = None
        if "futures_enabled" in body:
            want = bool(body["futures_enabled"])
            data.setdefault("execution", {})["futures_enabled"] = want
        if "paper_trading" in body:
            w = data.setdefault("execution", {}).setdefault("webull", {})
            w["paper_trading"] = bool(body["paper_trading"])
            CFG.setdefault("execution", {}).setdefault("webull", {})["paper_trading"] = w["paper_trading"]
            note("PAPER    Webull paper trading %s — reconnecting"
                 % ("ON" if w["paper_trading"] else "OFF"))
            want = want if want is not None else None
        if isinstance(body.get("simulation"), dict):
            sim = data.setdefault("simulation", {})
            sim.update(body["simulation"])
            # apply live so the next trade already obeys it
            if BOOK is not None:
                CFG["simulation"] = sim
                BOOK.realistic = bool(sim.get("realistic_fills", False))
                BOOK.fee_option = float(sim.get("fee_per_contract", 0.65))
                BOOK.fee_future = float(sim.get("fee_per_future", 1.24))
                if isinstance(sim.get("auto_ladder"), dict):
                    ld = sim["auto_ladder"]
                    BOOK.ladder_on = bool(ld.get("enabled", False))
                    BOOK.ladder_keep = int(ld.get("keep_runners", 2))
                    if ld.get("rungs"):
                        BOOK.ladder_rungs = ld["rungs"]
                ab = sim.get("auto_breakeven", {})
                BOOK.auto_be_on = bool(ab.get("enabled", False))
                BOOK.auto_be_pct = float(ab.get("at_pct", 10.0))
                BOOK.auto_be_frac = float(ab.get("sell_fraction", 0.10))

        # The one-click bracket strategy (LIVE-safe). Applied live so the next
        # trade already obeys it: 1 contract, the born stop, the ratchet.
        if isinstance(body.get("strategy"), dict):
            st = dict(CFG.get("strategy") or {}); st.update(body["strategy"])
            for _dead in ("take_profit_pct", "take_profit_hard_close"):
                st.pop(_dead, None)     # removed 9/17; an old popup may still send them
            data["strategy"] = st
            CFG["strategy"] = st
            # M13 (12/6 audit): this branch synced stop_pct but never
            # called apply_strategy_numbers, so arm/rung changes sent
            # this way didn't apply until restart. One write path now.
            apply_strategy_numbers()
            if BOOK is not None:
                # "enabled" means "the bracket runs at all"; the ratchet is
                # its only exit.
                bracket_on = bool(st.get("enabled"))
                BOOK.ratchet_on = bracket_on and bool(
                    st.get("ratchet_enabled", True))
                # the extra accounts' books follow the same strategy switch
                for _x in WB_EXTRA:
                    try:
                        _x["book"].ratchet_on = BOOK.ratchet_on
                    except Exception:                   # noqa: BLE001
                        pass
                if bracket_on and st.get("stop_loss_pct"):
                    BOOK.stop_pct = float(st["stop_loss_pct"])
                    _sync_stop_pct(BOOK.stop_pct)
            if BOOK is not None and BOOK.ratchet_on:
                # Arm/lock/step read off ratchet_tiers.TIERS — see the boot
                # banner above.
                _arm, _first, _step = _rt.TIERS[-1][1]
                _lock_txt = "BREAKEVEN" if abs(_first) < 1e-9 else ("+%.0f%%" % _first)
                note("STRATEGY ON: 1 contract, -%.1f%% stop to start, then at "
                     "+%.1f%% the stop goes to %s and every further "
                     "+%.1f%% locks another %.1f%%"
                     % (float(st.get("stop_loss_pct", 10)), _arm, _lock_txt,
                        _step, _step))
            else:
                note("STRATEGY %s: 1 contract, -%.1f%% born stop, ratchet %s"
                     % ("ON" if st.get("enabled") else "off",
                        float(st.get("stop_loss_pct", 10)),
                        "on" if st.get("ratchet_enabled", True) else "OFF"))

        # Where futures trade: Webull / NinjaTrader / Tradovate toggles plus
        # each one's account details. Merged (not replaced) so toggling one
        # broker never wipes another's saved credentials. Effective immediately.
        if isinstance(body.get("futures_brokers"), dict):
            fb = dict(CFG.get("futures_brokers") or {})
            incoming = body["futures_brokers"]
            if "webull" in incoming:
                fb["webull"] = bool(incoming["webull"])
            for bk in ("ninjatrader", "topstep"):
                if bk in incoming and isinstance(incoming[bk], dict):
                    cur = dict(fb.get(bk) or {})
                    cur.update(incoming[bk])
                    fb[bk] = cur
            data["futures_brokers"] = fb
            CFG["futures_brokers"] = fb
            # Fresh Topstep credentials get logged in RIGHT NOW, so the
            # popup's green box means "TopstepX accepted them" (8/17).
            if "topstep" in incoming:
                probe_topstep_key()
            _on = ["webull"] if fb.get("webull") else []
            if (fb.get("ninjatrader") or {}).get("enabled"):
                _on.append("ninjatrader")
            if (fb.get("topstep") or {}).get("enabled"):
                _on.append("topstep")
            note("FUTURES  trade from: %s" % (", ".join(_on) or "nothing selected"))

        # Extra Webull accounts (8/18): the popup sends the WHOLE list on
        # save (add/remove happens there). Keys are secrets — they live in
        # settings.json only, never echoed back. Connects right away so the
        # green check means "logged in", same promise as Topstep's.
        if isinstance(body.get("webull_extra_accounts"), list):
            _clean = []
            for a in body["webull_extra_accounts"]:
                if not isinstance(a, dict):
                    continue
                _e = {"name": str(a.get("name") or "").strip()[:24],
                      "app_key": str(a.get("app_key") or "").strip(),
                      "app_secret": str(a.get("app_secret") or "").strip(),
                      "enabled": bool(a.get("enabled", True)),
                      # Subscription month (his model, 8/20): "YYYY-MM".
                      # Active while it equals the current month; the popup
                      # stamps it when the toggle is flipped ON.
                      "paid_month": str(a.get("paid_month") or "").strip()[:7],
                      # Which account when the login has several (8/21).
                      "account_id": str(a.get("account_id") or "").strip()[:40]}
                # A resave with blanked secrets keeps the stored ones —
                # same only-fill-empty rule that fixed the Topstep email.
                for old in (EXEC.get("webull_extra_accounts") or []):
                    if str(old.get("name") or "").strip()[:24] == _e["name"]:
                        _e["app_key"] = _e["app_key"] or old.get("app_key", "")
                        _e["app_secret"] = (_e["app_secret"]
                                            or old.get("app_secret", ""))
                        _e["paid_month"] = (_e["paid_month"]
                                            or old.get("paid_month", ""))
                        _e["account_id"] = (_e["account_id"]
                                            or old.get("account_id", ""))
                if _e["name"]:
                    _clean.append(_e)
            data.setdefault("execution", {})["webull_extra_accounts"] = _clean
            CFG.setdefault("execution", {})["webull_extra_accounts"] = _clean
            EXEC["webull_extra_accounts"] = _clean
            note("ACCT     extra Webull accounts saved: %s"
                 % (", ".join(a["name"] for a in _clean) or "none"))
            try:
                _connect_extras()
            except Exception as _e:                     # noqa: BLE001
                note("ACCT     connect failed: %s" % str(_e)[:120])

        # INDEX MIRROR (9/13): the popup's "SPY/QQQ -> MES/MNQ mirror" switch.
        # Only the on/off travels — the map and the size live in settings.json
        # and are never sent by a browser.
        if "index_mirror" in body:
            _im = body["index_mirror"]
            _want = bool(_im.get("enabled") if isinstance(_im, dict) else _im)
            if _want and not index_mirror.live_exit_ready(CFG):
                return self._json(409, {"ok": False,
                    "why": "index mirror unavailable: no broker-side exit — turn "
                           "NinjaTrader on as the only futures broker and name an "
                           "ATM template per micro in settings"})
            _cur = dict((data.setdefault("execution", {})
                         .get("index_mirror") or {}))
            _cur.setdefault("map", {"SPY": "MES", "QQQ": "MNQ"})
            _cur.setdefault("qty", 1)
            _cur["enabled"] = _want
            data["execution"]["index_mirror"] = _cur
            CFG.setdefault("execution", {})["index_mirror"] = _cur
            EXEC["index_mirror"] = _cur
            note("MIRROR   %s" % ("ON — a SPY/QQQ entry now buys MES/MNQ "
                                  "instead of the option, one contract, "
                                  "25/50 bracket"
                                  if _want else
                                  "off — SPY/QQQ entries buy the option as "
                                  "usual (the shadow record keeps scoring it)"))

        # ENTRY SLACK (9/15): the same activation block the mirror gets.
        # Only 0 can be written from anywhere; a non-zero flip is refused
        # until reference/entry_slack_replay.py earns it.
        if "entry_slack_pct" in body:
            try:
                _want_slack = float(body["entry_slack_pct"] or 0)
            except (TypeError, ValueError):
                _want_slack = 0.0
            if _want_slack > 0 and not entry_slack.live_ready():
                return self._json(409, {"ok": False,
                    "why": "entry slack unavailable: activation is blocked "
                           "until reference/entry_slack_replay.py shows a net "
                           "gain outside its error bar"})
            data.setdefault("execution", {})["entry_slack_pct"] = 0
            CFG.setdefault("execution", {})["entry_slack_pct"] = 0
            EXEC["entry_slack_pct"] = 0
            note("SLACK    off — entries rest at the caller's price "
                 "(the replay keeps measuring what crossing would have done)")

        if "swings_paused" in body:
            data["swings_paused"] = bool(body["swings_paused"])
            CFG["swings_paused"] = bool(body["swings_paused"])
            note("SWING-OFF %s" % ("ON — swing calls (14+ DTE, or labelled "
                                   "swing) are refused; scalps trade normally"
                                   if CFG["swings_paused"]
                                   else "off — swings trade again"))

        if "pocket_scalps_only" in body:
            data["pocket_scalps_only"] = bool(body["pocket_scalps_only"])
            CFG["pocket_scalps_only"] = bool(body["pocket_scalps_only"])
            note("POCKET   %s" % ("ON — scalps enter :43-:51 only"
                                  if CFG["pocket_scalps_only"]
                                  else "off — any minute trades"))

        # Deepgram (voice ears) key — saved on this PC so it survives any
        # browser wipe or extension reinstall (his ask, 8/20: "put it once
        # and always active"). The extension restores itself from /dgkey.
        if "deepgram_key" in body:
            _dk = str(body["deepgram_key"] or "").strip()
            _v = data.setdefault("execution", {}).setdefault("voice", {})
            # NEVER WIPE ON EMPTY (12/6 audit): an empty POST used to erase
            # the stored key, and no format check existed anywhere — a key
            # pasted one character short failed silently as "ears stopped".
            # Shape check only (Deepgram keys are long hex-ish tokens); the
            # value itself is never logged.
            if not _dk:
                note("VOICE    empty Deepgram key POST ignored — stored key kept")
            elif len(_dk) < 20 or any(ch.isspace() for ch in _dk):
                note("VOICE    Deepgram key REJECTED: %d chars, doesn't look "
                     "like a Deepgram key (stored key kept)" % len(_dk))
            else:
                _v["deepgram_key"] = _dk
                CFG.setdefault("execution", {}).setdefault(
                    "voice", {})["deepgram_key"] = _dk
                EXEC.setdefault("voice", {})["deepgram_key"] = _dk
                note("VOICE    Deepgram key saved on this PC — the ears are "
                     "permanent now (survives browser reinstalls)")

        # AI reader — reading intelligence on the misses. The key is a secret,
        # so it lives in settings.json (gitignored, chmod 600), never the
        # browser. Empty key just turns it off.
        if any(k in body for k in ("ai_enabled", "ai_api_key", "ai_model")):
            ar = data.setdefault("execution", {}).setdefault("ai_reader", {})
            if "ai_api_key" in body:
                ar["api_key"] = str(body.get("ai_api_key") or "").strip()
            if "ai_model" in body:
                ar["model"] = str(body.get("ai_model") or "").strip()
            if "ai_enabled" in body:
                ar["enabled"] = bool(body["ai_enabled"])
            # Can't be on without a key.
            if not ar.get("api_key"):
                ar["enabled"] = False
            CFG.setdefault("execution", {})["ai_reader"] = dict(ar)
            EXEC["ai_reader"] = dict(ar)
            # A fresh key gets tested against Anthropic RIGHT NOW, so the
            # popup's ✅ means "works", never just "pasted" (8/17).
            if "ai_api_key" in body:
                probe_ai_key()

        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.chmod(path, 0o600)
        except OSError as e:
            return self._json(200, {"ok": False,
                                    "message": "couldn't save it: %s" % e})
        reload_settings()
        if "paper_trading" in body:
            try:
                connect_broker(quiet=True)   # re-point at paper/live endpoint
            except Exception:                # noqa: BLE001
                pass
        if want is not None:
            note("FUTURES  switch %s from the popup"
                 % ("ON — real futures orders are now allowed when live"
                    if want else "OFF"))

        return self._json(200, dict(self._status(), ok=True,
                                    message=("futures ON — his futures calls "
                                             "can now place real orders in "
                                             "live mode" if want else
                                             "saved")))

    def _set_props(self):
        """Prop-firm accounts, managed from the popup. Ops: add (full entry
        with credentials), toggle (enable/disable by name), remove (by name).
        Credentials are written to settings.json (chmod 600) and NEVER echoed
        back — the popup only ever sees name/platform/enabled."""
        try:
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:                                   # noqa: BLE001
            return self._json(400, {"ok": False, "message": "unreadable"})
        path = os.path.join(HERE, "settings.json")
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        props = data.get("props") or []
        msg = "saved"
        if isinstance(body.get("add"), dict):
            a = body["add"]
            entry = {"name": str(a.get("name") or "prop")[:40],
                     "platform": str(a.get("platform") or "webhook").lower(),
                     "username": str(a.get("username") or ""),
                     "password": str(a.get("password") or ""),
                     "extra": str(a.get("extra") or ""),
                     # armed by hand, later, on purpose — never at creation
                     "enabled": False}
            props = [p for p in props if p.get("name") != entry["name"]]
            props.append(entry)
            msg = "%s saved — it starts DISABLED; arm it in the list" % entry["name"]
        elif body.get("toggle"):
            for p in props:
                if p.get("name") == body["toggle"]:
                    p["enabled"] = not p.get("enabled")
                    msg = "%s is now %s" % (p["name"],
                                            "ARMED — real orders" if p["enabled"]
                                            else "disabled")
        elif body.get("remove"):
            props = [p for p in props if p.get("name") != body["remove"]]
            msg = "removed"
        data["props"] = props
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.chmod(path, 0o600)
        except OSError as e:
            return self._json(200, {"ok": False,
                                    "message": "couldn't save it: %s" % e})
        reload_settings()
        note("PROPS    %s" % msg)
        return self._json(200, dict(self._status(), ok=True, message=msg))

    def _set_room(self):
        """POST /rooms {"id": ..., "state": "on"|"off"} and/or {"id": ...,
        "rules": "bare,sym=SPX"} — THE ONE SWITCH (9/9): the popup flips
        a room here; rooms.txt is the only list, so the write lands there
        and every reader (both Chrome profiles, START HERE, the tools) sees
        the same truth. Never touches a trade."""
        try:
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(n) or b"{}")
        except (ValueError, TypeError):
            return self._json(400, {"ok": False, "why": "bad JSON"})
        ok, why = True, "nothing to change"
        if body.get("state") is not None:
            ok, why = set_room_state(body.get("id"), body.get("state"))
            if ok:
                note("ROOMS    %s -> %s (popup switch)" % (body.get("id"), body.get("state")))
        if ok and body.get("rules") is not None:
            ok, why = set_room_rules(body.get("id"), body.get("rules"))
            if ok:
                note("ROOMS    %s rules -> %s (popup)" % (body.get("id"), body.get("rules")))
        try:
            rooms = read_rooms()
        except Exception:                               # noqa: BLE001
            rooms = []
        return self._json(200 if ok else 400,
                          {"ok": ok, "why": why, "rooms": rooms,
                           "count": sum(1 for r in rooms if r["state"] == "on")})

    # ===== SELF-SERVE (test build 9/9) =====
    def _set_caller(self):
        """POST /callers {"name": ..., "state": "on"|"off"} — bench ONE
        trader without benching the room. An OPEN/ADD from a switched-off
        caller is refused at the door with a plain log line."""
        try:
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(n) or b"{}")
        except (ValueError, TypeError):
            return self._json(400, {"ok": False, "why": "bad JSON"})
        ok, why = set_caller_state(body.get("name"), str(body.get("state") or "").lower())
        return self._json(200 if ok else 400, {"ok": ok, "why": why,
                                               "callers": caller_stats()})

    def _set_numbers(self):
        """POST /numbers {"stop_loss_pct": 7.5, ...} — the Strategy panel.
        Validated against the ranges strategy_numbers() publishes, written
        to settings.json, applied live. G's decision by house rule; the
        popup makes him confirm."""
        try:
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(n) or b"{}")
        except (ValueError, TypeError):
            return self._json(400, {"ok": False, "why": "bad JSON"})
        ok, why = set_strategy_numbers(body)
        return self._json(200 if ok else 400, {"ok": ok, "why": why,
                                               "numbers": strategy_numbers()})

    def _fix(self):
        """POST /fix {"do": "restart_bridge"|"read_only_on"|"read_only_off"}
        — the buttons beside the needs-you list. Each is something G used to
        do with a .bat file; the button IS him doing it.

        READ ONLY (G, 9/16: "make me a read only no execute button") is
        execution.mode = "webhook": every room keeps reading, every alert is
        still parsed, judged and logged, and `live_order` at the dispatch
        boundary is forced False, so NOTHING is sent to the broker. Positions
        already open keep their resting stops at Webull — this stops new
        orders, it does not abandon what is held. Off is instant; back on
        needs the caller to mean it (read_only_off)."""
        try:
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(n) or b"{}")
        except (ValueError, TypeError):
            return self._json(400, {"ok": False, "why": "bad JSON"})
        do = str(body.get("do") or "")
        try:
            if do == "restart_bridge":
                with open(os.path.join(HERE, "bridge.restart"), "w", encoding="utf-8") as f:
                    f.write("popup %s\n" % time.strftime("%Y-%m-%d %H:%M:%S"))
                note("CODE     restart requested from the popup")
                return self._json(200, {"ok": True, "why": "restart queued — it goes the moment nothing is in flight"})
            if do in ("read_only_on", "read_only_off"):
                want = "webhook" if do == "read_only_on" else "dryrun"
                if MODE == want:
                    return self._json(200, {"ok": True, "read_only": MODE == "webhook",
                                            "why": "already %s" % ("READ ONLY — no orders"
                                                   if want == "webhook" else "able to trade")})
                ok, why = save_mode(want)
                note("MODE     %s (%s)"
                     % ("READ ONLY — no orders will be sent" if want == "webhook"
                        else "able to trade again; each room's own toggle still decides",
                        why))
                return self._json(200, {"ok": ok, "read_only": MODE == "webhook", "why": why})
        except OSError as e:
            return self._json(200, {"ok": False, "why": str(e)[:120]})
        return self._json(400, {"ok": False, "why": "unknown fix %r" % do})

    def _chan_names(self):
        """The extension tells us what each channel is REALLY called.

        9/4, G: "I rather every single channel have its original name, not
        like Platinum two, three or four — so when I go to Discord I know
        which channel we're talking about."

        The extension has always known this (it reads the channel header on
        every attach) and never told anyone, so rooms.txt kept hand-written
        labels like "Platinum-1" that match nothing a human sees. This lands
        them on disk; `rename_rooms.py` puts them into rooms.txt.
        Names only — nothing here trades, nothing is secret.
        """
        try:
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:                                   # noqa: BLE001
            return self._json(400, {"ok": False, "message": "unreadable"})
        names = body.get("names") or {}
        if not isinstance(names, dict) or not names:
            return self._json(400, {"ok": False, "message": "no names"})
        path = os.path.join(HERE, "chan_names.json")
        try:
            old = json.load(open(path, encoding="utf-8"))
        except Exception:                                   # noqa: BLE001
            old = {}
        added = 0
        for k, v in names.items():
            k, v = str(k), str(v or "").strip()
            if v and old.get(k) != v:
                old[k] = v
                added += 1
        if added:
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(old, f, indent=2, ensure_ascii=False)
            os.replace(tmp, path)
            note("ROOMS    learned %d channel name(s) from the extension — "
                 "run 'python rename_rooms.py' to put them in rooms.txt"
                 % added)
        return self._json(200, {"ok": True, "known": len(old), "new": added})

    def do_POST(self):
        # F-S4/L4 (12/6 audit): consume the body ONCE, up front, before
        # any early return can leave bytes unread on a kept-alive
        # connection. Handlers below keep their `self.rfile.read(n)`
        # shape — rfile is now a BytesIO over the exact bytes received.
        # The 16MB ceiling is the image lane's headroom; the order lane
        # enforces its own tighter cap below.
        try:
            _n = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            _n = 0
        if _n > 16 * 1024 * 1024:
            self.close_connection = True
            return self._json(413, {"ok": False,
                                    "error": "request body too large"})
        try:
            _raw = self.rfile.read(_n) if _n > 0 else b""
        except Exception:                               # noqa: BLE001
            self.close_connection = True
            return self._json(400, {"ok": False,
                                    "error": "unreadable request body"})
        self._raw_body = _raw
        import io as _io
        _orig_rfile = self.rfile
        self.rfile = _io.BytesIO(_raw)
        try:
            return self._do_post_routes()
        finally:
            # Restore the socket reader: handle_one_request reads the
            # NEXT request line from rfile, and a BytesIO at EOF would
            # close every kept-alive connection after one request.
            self.rfile = _orig_rfile

    def _do_post_routes(self):
        if not self._authorized():
            return self._json(403, {"ok": False, "error": "bad or missing X-Sniper-Token"})
        if self.path.startswith("/whopalive"):
            # Fire-and-forget ping from whopSelfHeal() (whop lane only, 9/10).
            _WHOP_ALIVE_AT[0] = time.time()
            return self._json(200, {"ok": True})
        if self.path.startswith("/reads"):
            return self._tape_reads()
        if self.path.startswith("/channames"):
            return self._chan_names()
        if self.path.startswith("/rooms"):
            return self._set_room()
        # ===== SELF-SERVE writes (test build 9/9) =====
        if self.path.startswith("/callers"):
            return self._set_caller()
        if self.path.startswith("/numbers"):
            return self._set_numbers()
        if self.path.startswith("/fix"):
            return self._fix()
        if self.path.startswith("/department-health"):
            try:
                import departments
                n = min(int(self.headers.get("Content-Length", 0)), 65536)
                body = json.loads(self.rfile.read(n))
                return self._json(200, {"ok": departments.save_extension_health(body)})
            except Exception:
                return self._json(400, {"ok": False})
        if self.path.startswith("/mode"):
            return self._set_mode()
        if self.path.startswith("/flatten"):
            return self._flatten()
        if self.path.startswith("/mark"):
            return self._mark()
        if self.path.startswith("/keys"):
            return self._set_keys()
        if self.path.startswith("/config"):
            return self._set_config()
        if self.path.startswith("/props"):
            return self._set_props()
        if self.path.startswith("/update"):
            return self._self_update()
        if self.path.startswith("/gateway_message"):
            return self._gateway_message()
        if self.path.startswith("/gateway_heartbeat"):
            return self._gateway_heartbeat()
        if self.path.startswith("/shadow-read"):
            return self._shadow_read()
        if self.path.startswith("/readimage"):
            return self._ai_read_image()
        if self.path.startswith("/read"):
            return self._ai_read()
        if self.path.startswith("/exportlog"):
            return self._export_log()

        if os.path.exists(os.path.join(HERE, "STOP")) or \
           os.path.exists(os.path.join(HERE, "STOP.txt")):
            note("BLOCKED  the STOP file is here, so nothing goes out")
            return self._reply(423, "the STOP file is in the folder — nothing fires")

        # L4 (12/6 audit): an order is a few hundred bytes of JSON; a
        # quarter-megabyte ceiling refuses a runaway/malicious body
        # before it is parsed into an order. The body was already
        # consumed by the pre-read above, so keep-alive stays clean.
        if len(getattr(self, "_raw_body", b"") or b"") > 256 * 1024:
            return self._reply(413, "that order body is too large — "
                                    "nothing was sent")
        try:
            n = int(self.headers.get("Content-Length", 0))
            order = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self._reply(400, "that wasn't a readable order")

        # CROSS-PATH DEDUP (12/6, gateway trial): this order's message id
        # claims its slot in the one registry both ingestion paths share.
        # While the gateway is healthy it usually claims first and this
        # post is the duplicate; if the gateway dies, these posts simply
        # start winning again. Voice orders carry no message id and are
        # outside the registry (see _gw_extension_claim).
        _gw_won, _gw_arrived = _gw_extension_claim(order)
        if not _gw_won:
            _gw_record_arrival(order.get("message_id"), "extension",
                               order.get("alert_at"), _gw_arrived,
                               "create", "duplicate",
                               room=order.get("room"))
            return self._reply(200, "duplicate — the gateway path already "
                               "placed this call; not sent twice")
        _gw_status, _gw_msg = process_order(order)
        _gw_record_arrival(order.get("message_id"), "extension",
                           order.get("alert_at"), _gw_arrived, "create",
                           "fired" if _gw_status == 200 else "refused",
                           room=order.get("room"))
        self._reply(_gw_status, _gw_msg)

    def log_message(self, *a):
        pass    # the default logger prints a line per request; note() is enough


def prove_paper_keys():
    """Connect to the Webull sandbox with the saved paper keys and confirm it
    actually lands in PAPER. A bad sandbox key 401s and WebullOptions.connect()
    quietly falls back to the live connection, so the real test isn't 'did it
    connect' — it's 'is it still paper afterward'. Places no orders."""
    w = EXEC.get("webull") or {}
    if not (w.get("paper_app_key") and w.get("paper_app_secret")):
        return False, "No paper (sandbox) key saved."
    try:
        import copy
        from webull_options import WebullOptions
        pcfg = copy.deepcopy(CFG)
        pcfg.setdefault("execution", {}).setdefault("webull", {})[
            "paper_trading"] = True
        pc = WebullOptions(pcfg)
        acct = pc.connect()
    except Exception as e:                              # noqa: BLE001
        return False, "Paper keys saved, but didn't connect: %s" % str(e)[:120]
    if getattr(pc, "paper", False):
        return True, ("Paper keys saved and working — simulated account %s. "
                      "Paper is your test engine, so it's already ON." % acct)
    return False, ("Paper keys saved, but were REJECTED (it fell back to live). "
                   "The sandbox key is a SEPARATE key from your live one — "
                   "re-check it.")


def broker_for(pos):
    """The client that owns a position. SAFE BY CONSTRUCTION: the live,
    real-money client is returned ONLY for a position explicitly flagged live;
    everything else routes to paper (or the primary/sim when there's no paper
    client). A position can therefore never reach the real account by accident."""
    if pos and pos.get("live"):
        return WB_LIVE
    return WB_PAPER if WB_PAPER is not None else WB


def connect_broker(quiet=False):
    """Build BOTH Webull connections — the sandbox (paper) client and the real
    (live) client — so a live room and a test room can run at the same time. WB
    is the primary (paper while testing) for quotes and no-position calls. Done
    at startup and whenever keys change."""
    global WB, WB_ERROR, WB_ACCOUNT, WB_PAPER, WB_LIVE
    import copy
    w = EXEC.get("webull") or {}
    have_live = bool(w.get("app_key") and w.get("app_secret"))
    have_paper = bool(w.get("paper_app_key") and w.get("paper_app_secret"))

    WB_PAPER = None
    WB_LIVE = None
    errs = []
    if have_live or have_paper:
        from webull_options import WebullOptions
        # Paper (sandbox) client — the test engine, built whenever a sandbox key
        # is in. Forced into paper mode regardless of the toggle.
        if have_paper:
            try:
                pc = copy.deepcopy(CFG)
                pc.setdefault("execution", {}).setdefault(
                    "webull", {})["paper_trading"] = True
                wbp = WebullOptions(pc)
                acctp = wbp.connect()
                if getattr(wbp, "paper", False):
                    # Paper pays the ASK (marketable), never sits on the bid —
                    # the sandbox has liquidity, so an entry should fill the
                    # instant it's read, not miss like a resting bid does live.
                    wbp.entry_price = "ask"
                    WB_PAPER = wbp
                    note("Webull PAPER connected — sim account %s (fills at ask)"
                         % acctp)
                else:
                    errs.append("the sandbox key didn't land in paper")
            except Exception as e:                      # noqa: BLE001
                errs.append("paper: %s" % str(e)[:90])
        # Live (real-money) client — built whenever live keys are in, kept ready
        # so a room flipped LIVE routes there instantly. Connecting reads the
        # account list only; it never places an order.
        if have_live:
            try:
                lc = copy.deepcopy(CFG)
                lc.setdefault("execution", {}).setdefault(
                    "webull", {})["paper_trading"] = False
                # PLUGGABLE BROKER (9/3). Opt-in and guarded: unless
                # execution.broker NAMES something other than webull, this is
                # byte-for-byte the old path. When it does name one (tradier /
                # tastytrade) the adapter is built instead, and if that fails
                # for any reason we fall back to Webull rather than leaving
                # the machine with no broker at all.
                _bname = str((CFG.get("execution") or {}).get("broker")
                             or "webull").lower().strip()
                wbl = None
                if _bname and _bname != "webull":
                    try:
                        import broker as _bk
                        wbl = _bk.get_broker(lc, _bname,
                                             require_execution=True)
                        note("BROKER   using %s instead of Webull — %s"
                             % (_bname, _bk.capabilities(wbl)))
                    except Exception as _be:            # noqa: BLE001
                        note("BROKER   %s failed to build (%s) — falling back "
                             "to Webull" % (_bname, str(_be)[:90]))
                        wbl = None
                if wbl is None:
                    wbl = WebullOptions(lc)
                acctl = wbl.connect()
                if not getattr(wbl, "paper", False):
                    WB_LIVE = wbl
                    note("Webull LIVE connected — real account %s (no orders "
                         "until a room is flipped REAL)" % acctl)
                else:
                    errs.append("the live keys came up paper")
            except Exception as e:                      # noqa: BLE001
                errs.append("live: %s" % str(e)[:90])

    # Options data (OPRA) rides on the LIVE account, not the sandbox. So when
    # both are connected, the paper client borrows the live client's quotes —
    # real ask/bid — while still filling on the sandbox. This is what makes
    # paper an honest test instead of a data-starved one. Read-only: quotes
    # only, never an order through the live connection.
    if WB_PAPER is not None and WB_LIVE is not None:
        WB_PAPER.quote_client = WB_LIVE
        note("paper quotes now come from the LIVE data feed (real OPRA prices, "
             "sandbox fills)")

    # Primary: prefer paper while testing, else live, else None (pure sim).
    WB = WB_PAPER or WB_LIVE
    # A fresh connection resets each executor's stop_pct to the config default,
    # so if the bracket strategy is on, push its stop back onto the new clients.
    _st = (CFG.get("strategy") or {})
    if _st.get("enabled") and _st.get("stop_loss_pct"):
        _sync_stop_pct(float(_st["stop_loss_pct"]))
    WB_ACCOUNT = str(getattr(WB, "account_id", "") or "") if WB is not None else ""
    WB_ERROR = "; ".join(errs)
    if not quiet:
        if WB is not None:
            print("  Webull connected%s%s"
                  % (" (paper)" if WB_PAPER is not None else "",
                     " + live ready" if WB_LIVE is not None else ""))
        elif have_live or have_paper:
            print("  Webull: NOT CONNECTED — %s" % (WB_ERROR or "unknown"))
        else:
            print("  Webull: no keys — the dry run assumes every bid filled.")
    build_book()
    load_state()      # swings survive restarts
    _connect_extras()  # more Webull accounts, each with its own book (8/18)
    # The Webull SDK's own debug log wrote ~700MB in a week (8/23). Quiet it
    # to warnings-only, and sweep rotations older than 2 days at every boot.
    try:
        import logging
        for _nm in list(logging.root.manager.loggerDict):
            if "webull" in _nm.lower():
                logging.getLogger(_nm).setLevel(logging.WARNING)
        # 9/3 CLEANUP: the sweeper only knew about webull_trade_sdk rotations,
        # so everything else piled up unwatched — 187MB of dead logs by then
        # (bridge.log.1/.2 75MB, webull_api rotations 32MB, the streaming
        # SDK's own log 20MB). Every audit tool that
        # scans a log got slower for it. Sweep EVERY rotated family, and
        # retire a live log that has grown past LOG_MAX_MB by rotating it
        # once to .old (never delete a live log — the day's story is in it).
        _cut = time.time() - 2 * 86400
        _ROT = ("webull_trade_sdk.log.", "webull_api.log.2",
                "bridge.log.", "webull_data_streaming_sdk.log.")
        for _fn in os.listdir(HERE):
            try:
                if not any(_fn.startswith(x) for x in _ROT):
                    continue
                _fp = os.path.join(HERE, _fn)
                if os.path.isfile(_fp) and os.path.getmtime(_fp) < _cut:
                    os.remove(_fp)
                    note("LOGS     swept %s (rotated, older than 2 days)" % _fn)
            except OSError:
                pass
        LOG_MAX_MB = 40
        for _live in ("bridge.log", "webull_api.log",
                      "webull_data_streaming_sdk.log"):
            try:
                _fp = os.path.join(HERE, _live)
                if os.path.isfile(_fp) and os.path.getsize(_fp) > LOG_MAX_MB * 1048576:
                    _old = _fp + ".old"
                    if os.path.exists(_old):
                        os.remove(_old)
                    os.rename(_fp, _old)
                    note("LOGS     %s passed %dMB — rolled to .old, starting fresh"
                         % (_live, LOG_MAX_MB))
            except OSError:
                pass
    except Exception:                                   # noqa: BLE001
        pass


def _install_network_failfast():
    """8/11: his internet blipped at 10:05 and 10:20 (DNS dead, host
    unreachable). Every Webull call then hung ~4 MINUTES inside the SDK — no
    default timeout — the popup's polls wedged behind them, the extension
    said "couldn't reach the bridge", and the XOM and GM entries died waiting.
    A connection that can't be made in 4 seconds isn't going to be made; a
    fast honest error beats a frozen bridge. This puts a default timeout on
    every requests call in the process (the Webull SDK rides on requests).
    Anything that passes its own timeout keeps it."""
    try:
        import requests
        if getattr(requests.sessions.Session.request, "_failfast", False):
            return
        _orig = requests.sessions.Session.request

        def _timed(self, method, url, **kw):
            if kw.get("timeout") is None:
                kw["timeout"] = (4, 8)          # connect, read — seconds
            return _orig(self, method, url, **kw)
        _timed._failfast = True
        requests.sessions.Session.request = _timed
    except Exception:                                   # noqa: BLE001
        pass


def main():
    import eastern
    # Own the socket before brokers or background workers start. A second
    # bridge must fail before both processes can manage the same account.
    _listen = str(EXEC.get("bridge_listen") or "127.0.0.1").strip() or "127.0.0.1"
    if _listen not in ("127.0.0.1", "localhost") and not str(EXEC.get("bridge_token") or ""):
        print("bridge_listen=%s IGNORED — set execution.bridge_token first. "
              "Staying on 127.0.0.1." % _listen)
        _listen = "127.0.0.1"
    try:
        server = ThreadingHTTPServer((_listen, PORT), Handler)
    except OSError as error:
        print("Bridge socket already owned or unavailable: %s" % error)
        return
    # DEADMAN FIRST (9/7) — before anything can start a thread. This bot runs
    # 23 of them, none were named, and NOTHING caught one dying: Python
    # prints an unhandled thread exception to stderr and the thread is just
    # gone, while the process keeps answering and the popup keeps drawing.
    # A ratchet watchdog that died at 10:02 looked exactly like a quiet
    # market until the account said otherwise.
    try:
        import deadman
        deadman.arm(note)
    except Exception as _de:                            # noqa: BLE001
        print("  deadman OFF (%s) — a dying thread will be silent again"
              % str(_de)[:70])
    _install_network_failfast()
    print("=" * 62)
    print("  DISCORD SNIPER BRIDGE")
    print("  started %s New York time" % eastern.now().strftime("%a %d %b %H:%M:%S"))
    # Worth printing: when this runs hidden by the morning alarm, bridge.log is
    # the only place you can find out what it thought the time was.
    print("  clock: %s" % eastern.source())
    print("  listening on http://127.0.0.1:%d  (this PC only)" % PORT)
    print("  mode: %s%s" % (MODE, "   <- nothing real is being sent"
                            if MODE == "dryrun" else "   <- REAL ORDERS"))
    print("  symbols: everything trades - no filters, his rule")
    print("  panic button: make a file called STOP in this folder")
    connect_broker()
    # Test the AI key against Anthropic and the Topstep key against
    # TopstepX once per boot — every popup ✅ means "the key answered",
    # never just "a box is filled" (8/17).
    try:
        probe_ai_key()
    except Exception:                                   # noqa: BLE001
        pass
    try:
        probe_topstep_key()
    except Exception:                                   # noqa: BLE001
        pass
    # Restart the bridge BY ITSELF when its own code changes on disk (his ask,
    # 8/21: "can you restart the bridge every time?" — now nobody has to).
    # Safe by construction: waits for the edit batch to SETTLE (60s with no
    # further change), refuses to restart onto code that doesn't compile, and
    # during market hours it holds the restart until after the close so a
    # mid-session swap can't blink the reader. Positions survive restarts
    # (state.json + re-adopt + stop re-arm), same as any START HERE.
    def _code_watch_loop():
        import py_compile
        def snap():
            out = {}
            try:
                for fn in os.listdir(HERE):
                    if fn.endswith(".py"):
                        try:
                            out[fn] = os.path.getmtime(os.path.join(HERE, fn))
                        except OSError:
                            pass
            except OSError:
                pass
            return out
        base = snap()
        pending_since = None
        warned_open = False
        _RF = os.path.join(HERE, "bridge.restart")
        while True:
            time.sleep(20)
            # FORCED RESTART (9/2, G: "restart automatically"): a NON-EMPTY
            # bridge.restart file skips the safe-window wait. Still compile-
            # checks; still refuses while a bid is WORKING (money in flight).
            # Armed pullback hunts are dropped and named in the log. Empty
            # file = inert (the sandbox can write but not delete).
            forced = False
            try:
                if os.path.exists(_RF) and os.path.getsize(_RF) > 0:
                    forced = True
                    try:
                        os.remove(_RF)
                    except OSError:
                        open(_RF, "w").close()
            except Exception:                           # noqa: BLE001
                forced = False
            cur = snap()
            if cur != base:
                if pending_since is None:
                    note("CODE     change on disk — will restart once it "
                         "settles (after the close if the market's open)")
                pending_since = time.time()
                base = cur
                if not forced:
                    continue
            if forced:
                try:
                    _h, _w = BOOK.restart_exposure() if BOOK is not None else ([], [])
                except Exception:                       # noqa: BLE001
                    _h, _w = [], ["?"]
                if _w:
                    note("CODE     forced restart REFUSED — bid working on %s; "
                         "try again when it fills or cancels" % ",".join(map(str, _w)))
                    continue
                try:
                    _hunts = sorted(_PULLBACK._armed) if (_PULLBACK is not None and _PULLBACK._armed) else []
                except Exception:                       # noqa: BLE001
                    _hunts = []
                note("CODE     forced restart (bridge.restart)%s" % (
                    " — dropping armed hunt(s): %s" % ", ".join(map(str, _hunts)) if _hunts else ""))
                pending_since = time.time() - 61
            if pending_since is None:
                continue
            if time.time() - pending_since < 60:
                continue                # let the whole edit batch finish
            try:
                import eastern
                _t = eastern.now()
                _mins = _t.hour * 60 + _t.minute
                is_open = _t.weekday() < 5 and \
                    (9 * 60 + 20) <= _mins <= (16 * 60 + 15)
            except Exception:                           # noqa: BLE001
                is_open = False
            if is_open and not forced:
                # SAFE-WINDOW RESTART (8/26, his ask: "restart automatically
                # when it's safe"). Mid-market, a new build no longer waits
                # for the close if NOTHING is in flight: no resting bids, no
                # armed pullback hunts, no position mid-close — checked twice
                # 20s apart so a call landing between checks wins. Held
                # positions don't block it (their stops rest at the broker
                # and the book restores them); that's been proven daily.
                def _in_flight():
                    try:
                        _h, _w = BOOK.restart_exposure()                             if BOOK is not None else ([], [])
                        if _w:
                            return True
                        if _PULLBACK is not None and _PULLBACK._armed:
                            return True
                    except Exception:                   # noqa: BLE001
                        return True     # can't tell = not safe
                    return False
                if _in_flight():
                    if not warned_open:
                        note("CODE     new build ready — waiting for a safe "
                             "window (or the close, whichever comes first)")
                        warned_open = True
                    continue
                time.sleep(20)
                if _in_flight():
                    continue
                note("CODE     safe window — nothing in flight, restarting "
                     "onto the new build now instead of waiting for the "
                     "close")
                # fall through to the compile-check + restart below
            # Exclude all final broker dispatches before the last exposure
            # check. Once held, this gate is never released on a successful
            # exec, so no request can slip into the shutdown gap.
            _DISPATCH_GATE.acquire()
            try:
                _h2, _w2 = (BOOK.restart_exposure()
                            if BOOK is not None else ([], []))
                _armed2 = bool(_PULLBACK is not None and _PULLBACK._armed)
            except Exception:                           # noqa: BLE001
                _w2, _armed2 = ["?"], True
            if _w2 or _armed2:
                _DISPATCH_GATE.release()
                continue
            ok = True
            for fn in sorted(cur):
                try:
                    py_compile.compile(os.path.join(HERE, fn), doraise=True)
                except Exception as e:                  # noqa: BLE001
                    note("CODE     %s doesn't compile (%s) — NOT restarting, "
                         "staying on the running build" % (fn, str(e)[:80]))
                    ok = False
                    break
            if not ok:
                _DISPATCH_GATE.release()
                pending_since = None
                warned_open = False
                continue
            note("CODE     restarting onto the new build")
            try:
                save_day()
            except Exception:                           # noqa: BLE001
                pass
            try:
                _restart_onto_disk()
            except Exception as e:                      # noqa: BLE001
                _DISPATCH_GATE.release()
                note("CODE     restart failed (%s) — the next START HERE "
                     "loads it" % e)
                pending_since = None
                warned_open = False
    threading.Thread(target=_code_watch_loop, daemon=True, name="code_watch_loop").start()

    # Keep the book in step with the REAL Webull account: adopt any open position
    # the book doesn't know about (one it never placed, or lost on a restart) so
    # a room's "all out" can actually flatten it. Runs once now and every 20s.
    _REARM_DAY = [""]
    _REARM_AT = [0.0]
    _EXTRA_RETRY_AT = [0.0]

    def _reconcile_loop():
        while True:
            try:
                # Once per day just after the open: swings held overnight get
                # their broker stop back (Webull's DAY-only sell legs died at
                # yesterday's close — the 8/31 S-swing lesson).
                _lt = time.localtime()
                _td = time.strftime("%Y-%m-%d")
                if (_lt.tm_wday < 5 and _lt.tm_hour * 60 + _lt.tm_min >= 571
                        and _REARM_DAY[0] != _td and BOOK is not None
                        and time.time() - _REARM_AT[0] >= 300):
                    _REARM_AT[0] = time.time()
                    try:
                        _n = BOOK.rearm_overnight_stops()
                        if _n:
                            note("STOP-SET  %d overnight swing stop(s) "
                                 "re-armed after the open" % _n)
                        # Mark the day complete only after every eligible swing
                        # has a guard. A transient broker failure retries in five
                        # minutes instead of suppressing re-arm for the day.
                        if not BOOK.overnight_stops_pending():
                            _REARM_DAY[0] = _td
                    except Exception:                   # noqa: BLE001
                        pass
                if BOOK is not None and WB is not None:
                    BOOK.drop_corrupt(note)
                    BOOK.purge_expired(note)
                    BOOK.adopt(broker_positions(), note)
                    # Stock-level hard-stop watchers are process-local threads.
                    # Restore them after a restart and keep one per position.
                    for _up in BOOK.underlying_stop_positions():
                        _ensure_underlying_stop_watch(dict(
                            _up, trader=_up.get("who"),
                            their_stop=_up.get("their_stop")))
                    # the other direction: positions HE closed at Webull
                    if BOOK.reconcile_gone(broker_positions(), note,
                                           trust_empty_live=bool(
                                               _POS.get("ok_live"))):
                        save_day()
            except Exception:                           # noqa: BLE001
                pass
            # A configured extra account that ISN'T connected (a 429 rate
            # limit at connect time — 8/21, L's switch to the funded account)
            # gets retried every 5 minutes until it lands, instead of waiting
            # for a restart or a popup save.
            try:
                _cfgd = [str(a.get("name") or "").strip()[:24]
                         for a in (EXEC.get("webull_extra_accounts") or [])
                         if a.get("enabled", True) and a.get("app_key")]
                _livec = {x["name"] for x in WB_EXTRA}
                if any(n not in _livec for n in _cfgd):
                    if time.time() - _EXTRA_RETRY_AT[0] > 300:
                        _EXTRA_RETRY_AT[0] = time.time()
                        note("ACCT     retrying the un-connected account(s) "
                             "— rate limits cool off")
                        _connect_extras()
            except Exception:                           # noqa: BLE001
                pass
            # Each extra account gets the same housekeeping against ITS OWN
            # broker view: adopt what it holds (so a room's "all out" can
            # flatten it, and hand trades get the same protection), and
            # notice what HE closed on that account himself.
            for _x in WB_EXTRA:
                try:
                    _rows = []
                    for _p in (_x["client"].positions() or []):
                        _d = dict(_p)
                        _d["live"] = True
                        _rows.append(_d)
                    try:
                        for _p in (_x["client"].futures_positions() or []):
                            _d = dict(_p)
                            _d["live"] = True
                            _rows.append(_d)
                    except Exception:                   # noqa: BLE001
                        pass
                    _x["book"].drop_corrupt(note)
                    _x["book"].purge_expired(note)
                    _x["book"].adopt(_rows, note)
                    if _x["book"].reconcile_gone(_rows, note):
                        save_day()
                except Exception:                       # noqa: BLE001
                    pass
            time.sleep(20)
    threading.Thread(target=_reconcile_loop, daemon=True, name="reconcile_loop").start()

    # AFTER-CLOSE LEARNING LOOP. The exact room text captured today is replayed
    # through the production parser, and every accumulated regression example
    # runs once per weekday after the extension's 4:30 room/export sweep. The
    # parser never self-modifies from untrusted chat; gaps enter a durable
    # review queue so the next tested source change fixes a class of messages
    # and the regression corpus prevents that mistake from returning.
    def _daily_audit_loop():
        import subprocess as _subprocess
        marker = os.path.join(HERE, "daily-audits", ".last-run")
        while True:
            try:
                import departments
                departments.health_tick()
            except Exception:
                pass
            try:
                import eastern
                now = eastern.now()
                day = now.date().isoformat()
                minutes = now.hour * 60 + now.minute
                prior = ""
                try:
                    with open(marker, encoding="utf-8") as fh:
                        prior = fh.read().strip()
                except OSError:
                    pass
                if now.weekday() < 5 and minutes >= 16 * 60 + 40 and prior != day:
                    os.makedirs(os.path.dirname(marker), exist_ok=True)
                    p = _subprocess.run(
                        [sys.executable, os.path.join(HERE, "daily_audit.py"), day],
                        cwd=HERE, text=True, encoding="utf-8", errors="replace",
                        capture_output=True, timeout=600)
                    last = ((p.stdout or "") + (p.stderr or "")).strip().splitlines()
                    status = "PASS" if p.returncode == 0 else "ATTENTION"
                    note("AUDIT    daily parser/ledger review %s — %s%s" %
                         (day, status, (" · " + last[0]) if last else ""))
                    tmp = marker + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as fh:
                        fh.write(day + "\n")
                    os.replace(tmp, marker)
            except Exception as exc:                   # noqa: BLE001
                note("AUDIT    daily review could not run (%s) — will retry"
                     % str(exc)[:120])
            time.sleep(60)
    threading.Thread(target=_daily_audit_loop, daemon=True,
                     name="daily_audit_loop").start()

    # ---- POSTCHECK (9/3, G: "confirm everything is running after every
    # trade to find errors fast"). Every terminal event — filled, closed,
    # stopped, nofill, trimmed — triggers a self-check 6s later. It asks
    # only things that have burned us before, and says ONE line: the ok
    # line, or exactly what's wrong. Read-only; it never trades.
    def _postcheck_loop():
        seen_id = [0]
        WATCH = ("filled", "closed", "stopped", "nofill", "trimmed", "failed",
                 "pulled")   # 9/3: a pull is exactly when a real fill hides
        first = [True]
        _last_sig = [None, 0.0]
        while True:
            try:
                time.sleep(3)
                if BOOK is None:
                    continue
                snap = BOOK.snapshot(seen_id[0])
                evs = [e for e in (snap.get("events") or [])
                       if str(e.get("kind")) in WATCH]
                if snap.get("events"):
                    seen_id[0] = max(int(e.get("id") or 0)
                                     for e in snap["events"])
                if first[0]:
                    first[0] = False          # boot backlog isn't news
                    continue
                if not evs:
                    continue
                time.sleep(6)                 # let the fill/cancel settle
                # A NAKED HOLD IS FIXED HERE, NOT JUST REPORTED (9/14 TSLA).
                # POSTCHECK is read-only about everything else, and check 3
                # below still only reports — but a live position holding with
                # no resting stop is the one finding that cannot wait for a
                # human to read a log line. The book re-arms it through the
                # same _arm_stop every entry uses (price off the actual fill,
                # exchange tick, clamped under the bid), throttled to one
                # attempt a minute per position. The snapshot is re-read just
                # below, so check 3 reports the state AFTER this ran.
                try:
                    BOOK.rearm_missing_stops()
                except Exception:                       # noqa: BLE001
                    pass
                # POST-MORTEM ON EVERY EXIT (9/9, G: "analyze every single
                # trade after exiting"). Each close/stop schedules
                # postmortem.py for that symbol 10.5 min out — after the
                # quote bus's after-exit linger has taped what happened next.
                # Writes postmortems/<date>_<occ>.md + master_postmortems.csv.
                # Its own thread, never raises, never touches an order.
                try:
                    for _e in evs:
                        if str(_e.get("kind")) in ("closed", "stopped") and _e.get("symbol"):
                            import postmortem as _pm
                            _pm.run_for_key_later(str(_e.get("symbol")))
                except Exception:                       # noqa: BLE001
                    pass
                # 9/9 BUG FIX — everything below used to read `snap`, which was
                # taken BEFORE that 6s sleep, so the check ran on pre-settle
                # data and defeated the whole point of waiting. The resting
                # stop routinely lands inside those 6 seconds, so POSTCHECK
                # cried "held with NO resting stop — watchdog only" on
                # positions that were already protected: SPY 9/9 filled
                # 11:03:39, stop confirmed resting at Webull 11:03:42,
                # POSTCHECK still called it unprotected at 11:03:47. False
                # alarms are not harmless here — they make a REAL naked
                # position indistinguishable from noise. Re-read the book now.
                try:
                    _fresh = BOOK.snapshot(0)
                    if _fresh and _fresh.get("positions"):
                        snap = dict(snap)
                        snap["positions"] = _fresh["positions"]
                        # check 5 (recorded exit vs the broker's fill) reads
                        # the table — give it the fresh one too (META 9/9)
                        snap["table"] = _fresh.get("table") or snap.get("table")
                except Exception:                       # noqa: BLE001
                    pass                      # stale is still better than none
                what = evs[-1]
                # ONE LINE PER EXIT (9/11): a stop produces two "stopped"
                # events seconds apart (trigger, then the fill) and they
                # land in different 3s polls — CPS 12:41:32 and 12:41:41
                # printed the same POSTCHECK twice. Same kind+symbol inside
                # 30s is the same trade; say it once.
                _sig = (str(what.get("kind")), str(what.get("symbol") or ""))
                if _sig == _last_sig[0] and time.time() - _last_sig[1] < 30:
                    continue
                _last_sig[0], _last_sig[1] = _sig, time.time()
                bad = []
                warn = []

                # 1. quote bus fresh? (a stale bus means blind stops)
                try:
                    qb = getattr(BOOK, "quotes", None)
                    st = qb.status() if qb is not None else None
                    if st is None:
                        warn.append("quote bus off")
                    else:
                        if float(st.get("last_sweep_ms") or 0) > 2500:
                            bad.append("quote sweep %.0fms (Webull slow or the "
                                       "batch shape broke)" % st["last_sweep_ms"])
                        if int(st.get("rate_limited") or 0) > 0:
                            warn.append("%d rate-limit backoff(s)" % st["rate_limited"])
                except Exception:                       # noqa: BLE001
                    warn.append("couldn't read the quote bus")

                # 2. price stream alive?
                try:
                    _s = getattr(WB, "stream", None)
                    if _s is None or not _s.status().get("connected"):
                        warn.append("price stream down (HTTP prices only)")
                except Exception:                       # noqa: BLE001
                    pass

                # 3. every position we HOLD has a real resting stop
                try:
                    for k, p in (snap.get("positions") or {}).items():
                        if p.get("state") != "filled" or int(p.get("qty") or 0) <= 0:
                            continue
                        if p.get("kind") == "future" or p.get("adopted"):
                            continue          # futures ride their own; his own trades are hands-off
                        if p.get("closing"):
                            # claim() clears stop_order_id THE MOMENT a close
                            # starts (pull stop, then sell) — that's the design,
                            # not a naked hold. 9/10 SPY 761C: claim() pulled the
                            # stop at :25, the sell filled at :30, and this loop's
                            # 6s-settle read landed at :29, right in that gap —
                            # false PROBLEM on a position claim() already owns
                            # and will finish (or release() restores the stop).
                            continue
                        sid = p.get("stop_order_id")
                        if not sid:
                            # A stop is placed WITH the order and rebased a
                            # beat after the fill (cancel + place). A position
                            # seconds old with no id yet is a stop in flight,
                            # not a naked hold — say "unconfirmed" and let the
                            # next pass (or the next event) look again.
                            _age = time.time() - float(p.get("opened") or 0)
                            if 0 <= _age < 20:
                                warn.append("%s's stop not confirmed yet (%.0fs "
                                            "old) — re-checking next pass"
                                            % (p.get("symbol"), _age))
                            else:
                                bad.append("%s is held with NO resting stop — "
                                           "watchdog only" % p.get("symbol"))
                            continue
                        try:
                            _stt, _q, _a = WB.order_status(sid)
                            if _stt != "working":
                                bad.append("%s stop %s is '%s' at Webull, not "
                                           "working" % (p.get("symbol"), sid[:8], _stt))
                        except Exception:               # noqa: BLE001
                            warn.append("couldn't verify %s's stop" % p.get("symbol"))
                except Exception:                       # noqa: BLE001
                    pass

                # 4. book vs broker: same contracts held?
                try:
                    rows = broker_positions() or []
                    if _POS.get("ok_live"):
                        bsyms = set(str(r.get("symbol") or "").upper() for r in rows
                                    if r.get("kind") != "future")
                        ksyms = set(str(p.get("symbol") or "").upper()
                                    for p in (snap.get("positions") or {}).values()
                                    if p.get("state") == "filled"
                                    and int(p.get("qty") or 0) > 0
                                    and p.get("kind") != "future"
                                    and not p.get("closing"))
                        ghost = ksyms - bsyms
                        if ghost:
                            bad.append("book holds %s, the account doesn't"
                                       % ",".join(sorted(ghost)))
                        # ORPHAN — the one that bit on 9/3: the ACCOUNT holds
                        # a contract the book has no live position for (SPY
                        # 771P sat there four hours after a bad "no fill").
                        # Anything the bot ever placed and now thinks it's
                        # flat on is an orphan; his own trades are adopted
                        # separately and skipped by size/adopted rules.
                        _knew = set()
                        for _p in (snap.get("positions") or {}).values():
                            if _p.get("kind") == "future":
                                continue
                            _knew.add("%s|%s|%s" % (str(_p.get("symbol") or "").upper(),
                                                    _p.get("strike"), _p.get("expiry")))
                        _live_keys = set()
                        for _p in (snap.get("positions") or {}).values():
                            if _p.get("state") == "filled" and int(_p.get("qty") or 0) > 0:
                                _live_keys.add("%s|%s|%s" % (str(_p.get("symbol") or "").upper(),
                                                             _p.get("strike"), _p.get("expiry")))
                        for _r in rows:
                            if _r.get("kind") == "future" or not _r.get("strike"):
                                continue
                            _k = "%s|%s|%s" % (str(_r.get("symbol") or "").upper(),
                                               _r.get("strike"), _r.get("expiry"))
                            if _k in _knew and _k not in _live_keys:
                                bad.append("the ACCOUNT holds %s %s%s x%s that the "
                                           "book thinks is closed — orphan, nothing "
                                           "is managing it"
                                           % (_r.get("symbol"), _r.get("strike"),
                                              "C" if str(_r.get("side")) == "CALLS" else "P",
                                              _r.get("qty")))
                except Exception:                       # noqa: BLE001
                    pass

                # 5. bot-recorded exit vs the broker's real fill (the WMT
                #    lesson: a +$4 trim journaled as +$0)
                try:
                    if str(what.get("kind")) in ("closed", "stopped", "trimmed"):
                        for r in (snap.get("table") or []):
                            if not r.get("exits"):
                                continue
                            if time.time() - float(r.get("closed") or 0) > 120:
                                continue
                            _last = r["exits"][-1]
                            # Anchored to THIS record's own open->close window
                            # (9/10), not a blanket "now minus 180s" — a
                            # blanket floor let a second round trip on the
                            # same contract inside that window (back-to-back
                            # SPY 758C, ~90s apart) win as "newest fill" when
                            # checking the FIRST trade's exit, false-alarming
                            # a $10 P&L mismatch that was really just the
                            # other trade's fill.
                            _real = WB.last_sell_fill(
                                r.get("symbol"), r.get("side"),
                                r.get("strike"), r.get("expiry"),
                                since=r.get("opened") or (time.time() - 180),
                                until=(float(r["closed"]) + 60)
                                      if r.get("closed") else None)
                            if _real and float(_last.get("price") or 0) > 0:
                                _d = abs(float(_real) - float(_last["price"]))
                                if _d >= 0.02:
                                    bad.append("%s recorded its exit at %.2f but "
                                               "the broker filled %.2f (P&L is "
                                               "wrong by $%.0f)"
                                               % (r.get("symbol"), float(_last["price"]),
                                                  float(_real),
                                                  _d * 100 * int(_last.get("qty") or 1)))
                except Exception:                       # noqa: BLE001
                    pass

                # 6. broker errors since the last check
                try:
                    _n = _err_count_since(POSTCHECK_AT[0])
                    POSTCHECK_AT[0] = time.time()
                    if _n >= 10:
                        warn.append("%d broker errors since the last trade" % _n)
                except Exception:                       # noqa: BLE001
                    pass

                _hdr = "POSTCHECK %s %s" % (str(what.get("kind")).upper(),
                                            what.get("symbol") or "")
                if bad:
                    note("%s — PROBLEM: %s" % (_hdr, "; ".join(bad[:4])))
                elif warn:
                    note("%s — ok, with notes: %s" % (_hdr, "; ".join(warn[:3])))
                else:
                    note("%s — all good: stop resting at Webull, quote bus fresh, "
                         "stream up, book matches the account" % _hdr)
            except Exception:                           # noqa: BLE001
                time.sleep(5)
    threading.Thread(target=_postcheck_loop, daemon=True, name="postcheck_loop").start()

    # GATEWAY TRIAL (12/6): names the failover in trades.log when the
    # gateway reader goes silent during market hours. Inert while
    # gateway_reader.enabled is false.
    _gw_start_failover_watch()

    # WHOP API READER removed 9/8 — it never fed (queried Whop with exp_ experience ids at guessed /v1/messages paths that 404). Whop now reads ONLY through the browser tab (whop.js), like Discord.

    print("=" * 62)
    print("Leave this window open. Close it and the extension can't trade.")
    # SECOND MACHINE (9/9): execution.bridge_listen = "0.0.0.0" (or this PC's
    # LAN IP) lets PC2's extension reach this bridge. It is honoured ONLY when
    # execution.bridge_token is set — without a secret the bridge stays on
    # loopback no matter what the setting says, and says so.
    if _listen != "127.0.0.1":
        print("Listening on %s:%s for a second PC — token required off loopback."
              % (_listen, PORT))
    try:
        server.serve_forever()
    except OSError as e:
        print("\nCouldn't start: %s" % e)
        print("Usually that means a bridge is already running in another "
              "window. Close it and try again.")
    except KeyboardInterrupt:
        print("\nBridge stopped.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
