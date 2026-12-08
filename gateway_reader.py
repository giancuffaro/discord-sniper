"""gateway_reader.py — a second pair of ears for the signal rooms (12/6).

THE TRIAL, PLAINLY
------------------
Gian's call (12/6): run a Discord Gateway reader for about a week on a
DUMMY account, LIVE, next to the Chrome extension, and let the bridge
arbitrate. This process connects to Discord's gateway websocket, watches
the same rooms the extension watches (extension/rooms.txt, state `on`),
and posts every message to the bridge's POST /gateway_message. The bridge
dedupes by message id across both paths — first arrival trades, second
is dropped — so the gateway usually wins on speed, and if it dies the
extension's posts simply start winning again. Failover is not a mode;
it is what the dedup registry does when one side goes quiet.

DUMMY ACCOUNT ONLY. Automating a user account violates Discord's Terms
of Service; accounts get banned for it. That risk is exactly why this
runs on a throwaway account and NEVER on Gian's main account. The token
comes from the environment (DISCORD_GATEWAY_TOKEN) or settings.json
(gateway_reader.token — that file is gitignored). It is never hardcoded,
never logged, and never appears in an error message.

WHAT THIS PROCESS CANNOT DO
---------------------------
It holds no broker credentials and knows no broker API. Its only outputs
are HTTP posts to the bridge on this same PC (127.0.0.1:8787) and two
local JSONL logs under gateway_trial/. It never sends a Discord message,
never sets a presence, never makes a REST call. The bridge decides what
trades; this file only hears and forwards.

MINIMAL FOOTPRINT
-----------------
Gateway v10, JSON encoding, three intents and no more: GUILDS (1<<0),
GUILD_MESSAGES (1<<9), MESSAGE_CONTENT (1<<15 — without it message text
arrives empty; for bots this is a privileged intent requiring approval,
while a user account simply receives content for channels it can view).
Identify properties are plain and generic. Heartbeats follow Discord's
rules (jittered first beat, ACK tracking, zombie detection), sessions
RESUME when Discord allows it, and the close-code table is honoured:
4004 (auth failed) and 4013/4014 (bad intents) stop the reader for good
with a plain log line instead of retrying into a ban.

Run it by hand:  python gateway_reader.py
It exits immediately unless gateway_reader.enabled is true in
settings.json (or GATEWAY_READER_ENABLED=1). The bridge enforces the
same switch on its side, so flipping it off stops gateway trades even
if this process is still running.
"""

import asyncio
import hashlib
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_GATEWAY_URL = "wss://gateway.discord.gg/?v=10&encoding=json"
DEFAULT_BRIDGE_URL = "http://127.0.0.1:8787"

# Gateway opcodes (Discord docs, Gateway v10).
OP_DISPATCH = 0
OP_HEARTBEAT = 1
OP_IDENTIFY = 2
OP_RESUME = 6
OP_RECONNECT = 7
OP_INVALID_SESSION = 9
OP_HELLO = 10
OP_HEARTBEAT_ACK = 11

INTENT_GUILDS = 1 << 0
INTENT_GUILD_MESSAGES = 1 << 9
INTENT_MESSAGE_CONTENT = 1 << 15
INTENTS = INTENT_GUILDS | INTENT_GUILD_MESSAGES | INTENT_MESSAGE_CONTENT

# Close codes that must never be retried: retrying a rejected token or a
# disallowed intent only deepens the hole. 4004 = authentication failed,
# 4010/4011/4012 = shard/API-version errors, 4013/4014 = invalid or
# disallowed intents.
STOP_CODES = {4004, 4010, 4011, 4012, 4013, 4014}
# Codes where the session may be resumed (Discord's table: reconnect yes,
# resume yes). 4006 (session no longer valid) reconnects fresh instead.
RESUME_CODES = {4000, 4001, 4002, 4003, 4005, 4007, 4008, 4009}
FRESH_CODES = {4006}

BACKOFF_START_S = 1.0
BACKOFF_CAP_S = 60.0
HEARTBEAT_POST_S = 10.0


def _now_iso():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_discord_ts(value):
    """Discord's ISO timestamp → epoch seconds (float) or None."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt.timestamp()
    except (ValueError, TypeError):
        return None


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

def load_settings(path=None):
    path = path or os.path.join(HERE, "settings.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def reader_enabled(settings, env=None):
    env = os.environ if env is None else env
    raw = env.get("GATEWAY_READER_ENABLED")
    if raw is not None and str(raw).strip() != "":
        return str(raw).strip().lower() in ("1", "true", "yes", "on")
    return bool((settings.get("gateway_reader") or {}).get("enabled"))


def load_token(settings, env=None):
    """The dummy account's token. Env wins; settings.json is the fallback.
    Returns "" when absent — the caller exits with a plain message."""
    env = os.environ if env is None else env
    token = str(env.get("DISCORD_GATEWAY_TOKEN") or "").strip()
    if token:
        return token
    return str((settings.get("gateway_reader") or {}).get("token")
               or "").strip()


def parse_rooms(text):
    """extension/rooms.txt → the Discord rooms the trial watches.

    Same grammar the bridge's read_rooms() uses: id|url|label|group|state.
    Only state `on` and only numeric Discord ids — Whop rooms stay on the
    extension (Whop has no Discord gateway to hear them with)."""
    rooms = []
    for ln in str(text or "").splitlines():
        t = ln.strip()
        if not t or t.startswith("#"):
            continue
        p = [x.strip() for x in t.split("|")]
        if len(p) < 4 or not p[0].isdigit():
            continue
        state = (p[4] if len(p) > 4 and p[4] else "on").lower()
        if state != "on":
            continue
        m = re.search(r"/channels/(\d+)/(\d+)", p[1])
        rooms.append({"id": p[0], "url": p[1], "label": p[2],
                      "group": p[3], "state": state,
                      "guild_id": m.group(1) if m else "",
                      "rules": p[5] if len(p) > 5 else ""})
    return rooms


def load_rooms(path=None):
    path = path or os.path.join(HERE, "extension", "rooms.txt")
    try:
        with open(path, encoding="utf-8") as f:
            return parse_rooms(f.read())
    except OSError:
        return []


def watched_channels(settings, rooms):
    """settings gateway_reader.channels narrows the rooms.txt list when
    set; empty means every `on` Discord room."""
    want = [str(x) for x in
            ((settings.get("gateway_reader") or {}).get("channels") or [])]
    ids = [r["id"] for r in rooms]
    if want:
        ids = [c for c in ids if c in want]
    return set(ids)


# --------------------------------------------------------------------------
# Message shaping — the gateway's words, flattened the way the DOM shows
# --------------------------------------------------------------------------

_MENTION_USER = re.compile(r"<@[!]?\d+>")
_MENTION_ROLE = re.compile(r"<@&\d+>")
_MENTION_CHAN = re.compile(r"<#(\d+)>")
_EMOJI = re.compile(r"<a?:(\w+):\d+>")
_TIMESTAMP = re.compile(r"<t:\d+(?::\w)?>")


def normalize_text(text, channel_names=None):
    """Approximate what the extension's DOM read shows: markdown emphasis
    gone, mentions rendered as names/tokens, emoji as :name:. The bridge
    hashes a further-normalized form for dedup, so small differences here
    cannot split one message into two trades."""
    t = str(text or "")
    t = _TIMESTAMP.sub("", t)
    t = _EMOJI.sub(r":\1:", t)
    names = channel_names or {}
    t = _MENTION_CHAN.sub(
        lambda m: "#" + names.get(m.group(1), "channel"), t)
    t = _MENTION_ROLE.sub("@role", t)
    t = _MENTION_USER.sub("@user", t)
    t = t.replace("**", "").replace("__", "").replace("~~", "")
    t = t.replace("`", "")
    t = re.sub(r"(?m)^>\s?", "", t)
    return re.sub(r"\s+", " ", t).strip()


def flatten_message(d, channel_names=None):
    """MESSAGE_CREATE payload → the one-line text the parser reads.

    Mirrors content.js textOf(): body first, then each embed's author,
    title, description, field name/value pairs and footer, in order.
    Bot alerts live in embeds — missing one part is how a whole call
    goes dark (the 8/30 embed-race lesson)."""
    parts = []
    if d.get("content"):
        parts.append(str(d["content"]))
    for emb in d.get("embeds") or []:
        if not isinstance(emb, dict):
            continue
        author = emb.get("author") or {}
        if author.get("name"):
            parts.append(str(author["name"]))
        if emb.get("title"):
            parts.append(str(emb["title"]))
        if emb.get("description"):
            parts.append(str(emb["description"]))
        for field in emb.get("fields") or []:
            if isinstance(field, dict):
                if field.get("name"):
                    parts.append(str(field["name"]))
                if field.get("value"):
                    parts.append(str(field["value"]))
        footer = emb.get("footer") or {}
        if footer.get("text"):
            parts.append(str(footer["text"]))
    return normalize_text(" ".join(parts), channel_names)


def display_author(d):
    """What the DOM's username element shows: server nick, else global
    display name, else the account username."""
    member = d.get("member") or {}
    if member.get("nick"):
        return str(member["nick"])
    author = d.get("author") or {}
    return str(author.get("global_name") or author.get("username") or "?")


def image_urls(d):
    """Uploaded images only — the vision lane's input. Embed thumbnails
    are link previews, not uploads, and stay out (content.js imagesOf
    keeps real attachments only)."""
    urls = []
    for att in d.get("attachments") or []:
        if not isinstance(att, dict):
            continue
        ctype = str(att.get("content_type") or "")
        name = str(att.get("filename") or "")
        if ctype.startswith("image/") or re.search(
                r"\.(png|jpe?g|gif|webp)$", name, re.I):
            if att.get("url"):
                urls.append(str(att["url"]))
    return urls[:3]


def shape_record(d, event, received_wall, received_mono, channel_names=None):
    """One gateway_messages.jsonl record + the bridge payload share this
    shaping so the local log and the bridge see identical words."""
    author = d.get("author") or {}
    text = flatten_message(d, channel_names) if event != "delete" else ""
    discord_ts = _parse_discord_ts(d.get("timestamp"))
    return {
        "message_id": str(d.get("id") or ""),
        "channel_id": str(d.get("channel_id") or ""),
        "guild_id": str(d.get("guild_id") or ""),
        "author_id": str(author.get("id") or ""),
        "author_username": str(author.get("username") or ""),
        "author": display_author(d),
        "event_type": event,
        "content": text,
        "content_sha256": hashlib.sha256(
            text.encode("utf-8", "replace")).hexdigest(),
        "attachments": [{"filename": str(a.get("filename") or ""),
                         "url": str(a.get("url") or "")}
                        for a in (d.get("attachments") or [])
                        if isinstance(a, dict)],
        "has_embeds": bool(d.get("embeds")),
        "discord_ts": d.get("timestamp"),
        "discord_ts_epoch": discord_ts,
        "edited_timestamp": d.get("edited_timestamp"),
        "received_wall": received_wall,
        "received_mono": received_mono,
    }


def bridge_payload(record, d):
    """POST /gateway_message body — the fields the bridge intake reads."""
    return {
        "mid": record["message_id"],
        "channelId": record["channel_id"],
        "guildId": record["guild_id"],
        "author": record["author"],
        "authorId": record["author_id"],
        "text": record["content"],
        "postedAt": (int(record["discord_ts_epoch"] * 1000)
                     if record["discord_ts_epoch"] else None),
        "receivedAt": int(record["received_wall"] * 1000),
        "images": image_urls(d),
        "event": record["event_type"],
        "reply": bool(d.get("referenced_message")),
    }


# --------------------------------------------------------------------------
# Bridge client (stdlib only; the bridge is on this PC)
# --------------------------------------------------------------------------

class BridgeClient:
    def __init__(self, base_url=DEFAULT_BRIDGE_URL, token="", opener=None):
        self.base = str(base_url or DEFAULT_BRIDGE_URL).rstrip("/")
        self._token = token or ""
        self._opener = opener or urllib.request.urlopen

    def _post(self, path, payload, timeout=5.0):
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.base + path, data=data, method="POST",
            headers={"Content-Type": "application/json"})
        if self._token:
            req.add_header("X-Sniper-Token", self._token)
        with self._opener(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
            try:
                return json.loads(body) if body else {}
            except ValueError:
                return {}

    def post_message(self, payload):
        """Three tries on a refused socket (a bridge restart mid-call),
        exactly the extension's sendOrder discipline: an HTTP answer —
        even a refusal — means the bridge heard it, so never retry."""
        last = None
        for attempt in range(3):
            if attempt:
                time.sleep(0.8)
            try:
                return self._post("/gateway_message", payload)
            except urllib.error.HTTPError as e:
                try:
                    return json.loads(e.read().decode("utf-8", "replace"))
                except Exception:                       # noqa: BLE001
                    return {"ok": False, "why": "http %s" % e.code}
            except Exception as e:                      # noqa: BLE001
                last = e
        return {"ok": False, "why": "bridge unreachable: %s"
                % type(last).__name__}

    def post_heartbeat(self, payload):
        try:
            return self._post("/gateway_heartbeat", payload, timeout=3.0)
        except Exception:                               # noqa: BLE001
            return {}


# --------------------------------------------------------------------------
# Gateway client
# --------------------------------------------------------------------------

class TransportClosed(Exception):
    def __init__(self, code=None, reason=""):
        super().__init__("transport closed (%s)" % code)
        self.code = code
        self.reason = reason


class WebsocketsTransport:
    """The real transport. `websockets` is imported lazily so the test
    suite (and a PC without the package) can still import this module."""

    def __init__(self):
        self._ws = None

    async def connect(self, url):
        try:
            import websockets
        except ImportError:
            raise RuntimeError(
                "the 'websockets' package is not installed — run "
                "pip install websockets (it is in requirements.txt)")
        self._ws = await websockets.connect(url, max_size=2 ** 22)

    async def send(self, text):
        await self._ws.send(text)

    async def recv(self):
        try:
            return await self._ws.recv()
        except Exception as e:                          # noqa: BLE001
            code = getattr(e, "code", None)
            raise TransportClosed(code, str(e)[:120])

    async def close(self, code=1000):
        if self._ws is not None:
            try:
                await self._ws.close(code=code)
            except Exception:                           # noqa: BLE001
                pass
            self._ws = None


def build_identify(token):
    """Minimal identify: three intents, plain properties, no presence.
    The token rides here and NOWHERE else — this payload is never logged."""
    return {"op": OP_IDENTIFY, "d": {
        "token": token,
        "intents": INTENTS,
        "properties": {"os": "windows", "browser": "gateway_reader",
                       "device": "gateway_reader"},
    }}


def build_resume(token, session_id, seq):
    return {"op": OP_RESUME, "d": {
        "token": token, "session_id": session_id, "seq": seq}}


def build_heartbeat(seq):
    return {"op": OP_HEARTBEAT, "d": seq}


def decide_after_close(code, have_session):
    """(action, log_line): action is stop | resume | fresh."""
    if code in STOP_CODES:
        if code == 4004:
            return "stop", ("token rejected — do not retry. The dummy "
                            "account's token is wrong or revoked; get a "
                            "fresh one and restart by hand.")
        return "stop", ("gateway closed with %s (invalid or disallowed "
                        "intents / API version) — stopping; retrying "
                        "cannot fix this" % code)
    if code in FRESH_CODES:
        return "fresh", "session no longer valid — reconnecting fresh"
    if code in RESUME_CODES or code in (1000, 1001, None):
        if have_session:
            return "resume", "connection lost (%s) — resuming session" % code
        return "fresh", "connection lost (%s) — reconnecting" % code
    return ("resume" if have_session else "fresh"), \
        "connection closed (%s) — reconnecting" % code


def next_backoff(current, rng=None):
    """Exponential 1s → 60s cap with jitter. Returns (delay, next_base)."""
    rng = rng or random
    delay = min(BACKOFF_CAP_S, current) * (0.5 + rng.random())
    return delay, min(BACKOFF_CAP_S, current * 2)


class JsonlWriter:
    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(path), exist_ok=True)

    def write(self, row):
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


class GatewayReader:
    """The session state machine. Transport and clock are injectable so
    the whole lifecycle runs offline in tests."""

    def __init__(self, token, channels, bridge, transport_factory=None,
                 gateway_url=DEFAULT_GATEWAY_URL, out_dir=None,
                 wall_clock=None, mono_clock=None, rng=None, log=None):
        self._token = token
        self.channels = set(str(c) for c in channels)
        self.bridge = bridge
        self.transport_factory = transport_factory or WebsocketsTransport
        self.gateway_url = gateway_url
        out_dir = out_dir or os.path.join(HERE, "gateway_trial")
        self.messages_out = JsonlWriter(
            os.path.join(out_dir, "gateway_messages.jsonl"))
        self.events_out = JsonlWriter(
            os.path.join(out_dir, "gateway_events.jsonl"))
        self.wall = wall_clock or time.time
        self.mono = mono_clock or time.monotonic
        self.rng = rng or random
        self.log = log or (lambda line: print(
            "%s  %s" % (datetime.now().strftime("%H:%M:%S"), line),
            flush=True))
        self.seq = None
        self.session_id = None
        self.resume_url = None
        self.heartbeat_interval = None
        self._next_heartbeat = None
        self._awaiting_ack = False
        self.connected_at = None
        self.self_id = None
        self.channel_names = {}
        self.stopped = False
        self.stop_reason = ""
        self._backoff = BACKOFF_START_S
        self._last_heartbeat_post = 0.0
        self.counts = {"create": 0, "update": 0, "delete": 0,
                       "forwarded": 0, "duplicates": 0, "ignored": 0}

    # -- records ------------------------------------------------------
    def _event(self, kind, **fields):
        row = {"event": kind, "wall": self.wall(), "mono": self.mono(),
               "iso": _now_iso()}
        row.update(fields)
        try:
            self.events_out.write(row)
        except OSError:
            pass

    def _post_heartbeat(self, connected, state):
        self._last_heartbeat_post = self.mono()
        self.bridge.post_heartbeat({
            "connected": connected, "state": state,
            "connectedAt": (int(self.connected_at * 1000)
                            if self.connected_at else None),
            "ts": int(self.wall() * 1000),
            "channels": len(self.channels)})

    # -- payload handling ----------------------------------------------
    def handle_hello(self, d):
        self.heartbeat_interval = float(d.get("heartbeat_interval") or 0) \
            / 1000.0
        # Discord: first heartbeat after interval * random(0,1).
        self._next_heartbeat = self.mono() + \
            self.heartbeat_interval * self.rng.random()
        self._awaiting_ack = False
        self._event("hello", heartbeat_interval_s=self.heartbeat_interval)
        if self.session_id and self.resume_url:
            return build_resume(self._token, self.session_id, self.seq)
        return build_identify(self._token)

    def heartbeat_due(self, now=None):
        now = self.mono() if now is None else now
        return (self._next_heartbeat is not None
                and now >= self._next_heartbeat)

    def missed_ack(self, now=None):
        """A heartbeat went out and no ACK came back before the next one
        fell due — the connection is a zombie; Discord's own advice is
        to close and resume."""
        return self._awaiting_ack and self.heartbeat_due(now)

    def mark_heartbeat_sent(self):
        self._awaiting_ack = True
        self._next_heartbeat = self.mono() + self.heartbeat_interval

    def handle_ack(self):
        self._awaiting_ack = False

    def handle_dispatch(self, t, d, s):
        if s is not None:
            self.seq = s
        if t == "READY":
            self.session_id = d.get("session_id")
            self.resume_url = d.get("resume_gateway_url") or self.resume_url
            user = d.get("user") or {}
            self.self_id = str(user.get("id") or "")
            self.connected_at = self.wall()
            self._backoff = BACKOFF_START_S
            for guild in d.get("guilds") or []:
                for ch in guild.get("channels") or []:
                    if ch.get("id") and ch.get("name"):
                        self.channel_names[str(ch["id"])] = str(ch["name"])
            self._event("ready", session_id=self.session_id,
                        guilds=len(d.get("guilds") or []))
            self.log("gateway connected as %s — watching %d channels"
                     % (user.get("username") or "?", len(self.channels)))
            self._post_heartbeat(True, "ready")
            return
        if t == "RESUMED":
            self.connected_at = self.wall()
            self._backoff = BACKOFF_START_S
            self._event("resumed")
            self.log("gateway session resumed")
            self._post_heartbeat(True, "resumed")
            return
        if t in ("MESSAGE_CREATE", "MESSAGE_UPDATE", "MESSAGE_DELETE"):
            event = {"MESSAGE_CREATE": "create",
                     "MESSAGE_UPDATE": "update",
                     "MESSAGE_DELETE": "delete"}[t]
            self.handle_message(d, event)
            return
        # Everything else (GUILD_CREATE, typing, presence...) is heard
        # and deliberately not acted on. Read-only means read-only.

    def handle_message(self, d, event):
        channel_id = str(d.get("channel_id") or "")
        if channel_id not in self.channels:
            self.counts["ignored"] += 1
            return
        if not d.get("guild_id"):
            self.counts["ignored"] += 1
            return      # DMs are never watched rooms
        author_id = str((d.get("author") or {}).get("id") or "")
        if self.self_id and author_id == self.self_id:
            self.counts["ignored"] += 1
            return      # the dummy never trades its own words
        record = shape_record(d, event, self.wall(), self.mono(),
                              self.channel_names)
        self.counts[event] = self.counts.get(event, 0) + 1
        try:
            self.messages_out.write(record)
        except OSError:
            pass
        result = self.bridge.post_message(bridge_payload(record, d))
        self.counts["forwarded"] += 1
        if isinstance(result, dict) and result.get("why") == "duplicate":
            self.counts["duplicates"] += 1

    def handle_payload(self, payload):
        """One gateway frame → an optional frame to send back."""
        op = payload.get("op")
        if op == OP_HELLO:
            return self.handle_hello(payload.get("d") or {})
        if op == OP_HEARTBEAT:
            return build_heartbeat(self.seq)
        if op == OP_HEARTBEAT_ACK:
            self.handle_ack()
            return None
        if op == OP_RECONNECT:
            raise TransportClosed(4000, "gateway asked to reconnect")
        if op == OP_INVALID_SESSION:
            resumable = bool(payload.get("d"))
            self._event("invalid_session", resumable=resumable)
            if not resumable:
                self.session_id = None
                self.resume_url = None
                self.seq = None
            raise TransportClosed(4000 if resumable else 4006,
                                  "invalid session")
        if op == OP_DISPATCH:
            self.handle_dispatch(payload.get("t"), payload.get("d") or {},
                                 payload.get("s"))
        return None

    # -- run loop --------------------------------------------------------
    async def _session(self, transport, url):
        await transport.connect(url)
        self._event("connect", url=url.split("?")[0])
        self._next_heartbeat = None
        while not self.stopped:
            timeout = None
            if self._next_heartbeat is not None:
                timeout = max(0.05, self._next_heartbeat - self.mono())
            try:
                raw = await asyncio.wait_for(transport.recv(), timeout)
            except asyncio.TimeoutError:
                if self.missed_ack():
                    self._event("heartbeat_miss")
                    self.log("gateway heartbeat missed its ACK — "
                             "treating the connection as dead and "
                             "resuming")
                    raise TransportClosed(4000, "heartbeat ack missed")
                if self.heartbeat_due():
                    await transport.send(
                        json.dumps(build_heartbeat(self.seq)))
                    self.mark_heartbeat_sent()
                continue
            try:
                payload = json.loads(raw)
            except (ValueError, TypeError):
                continue
            reply = self.handle_payload(payload)
            if reply is not None:
                await transport.send(json.dumps(reply))
                if reply.get("op") in (OP_IDENTIFY, OP_RESUME):
                    self._event("identify_sent" if reply["op"] == OP_IDENTIFY
                                else "resume_sent")
            if self.mono() - self._last_heartbeat_post >= HEARTBEAT_POST_S:
                self._post_heartbeat(True, "connected")

    async def run(self):
        while not self.stopped:
            url = self.resume_url or self.gateway_url
            if self.resume_url and "?" not in url:
                url = url.rstrip("/") + "/?v=10&encoding=json"
            transport = self.transport_factory()
            try:
                await self._session(transport, url)
            except TransportClosed as e:
                await transport.close()
                action, line = decide_after_close(
                    e.code, bool(self.session_id))
                self._event("disconnect", code=e.code, action=action)
                self._post_heartbeat(False, "disconnected")
                if action == "stop":
                    self.stopped = True
                    self.stop_reason = line
                    self.log(line)
                    self._event("stopped", code=e.code, reason=line)
                    break
                if action == "fresh":
                    self.session_id = None
                    self.resume_url = None
                    self.seq = None
                self.log(line)
            except Exception as e:                      # noqa: BLE001
                await transport.close()
                self._event("disconnect", code=None,
                            error=type(e).__name__)
                self._post_heartbeat(False, "disconnected")
                self.log("gateway connection error (%s) — reconnecting"
                         % type(e).__name__)
            if self.stopped:
                break
            delay, self._backoff = next_backoff(self._backoff, self.rng)
            self._event("reconnect_scheduled", delay_s=round(delay, 2))
            await asyncio.sleep(delay)
        return 0


def main(argv=None):
    settings = load_settings()
    if not reader_enabled(settings):
        print("gateway_reader is OFF (settings.json gateway_reader.enabled "
              "is not true). Flip it to true to start the trial reader — "
              "the bridge enforces the same switch on its side.")
        return 2
    token = load_token(settings)
    if not token:
        print("no gateway token found. Put the DUMMY account's token in "
              "the DISCORD_GATEWAY_TOKEN environment variable or in "
              "settings.json under gateway_reader.token. Never use your "
              "main account's token here.")
        return 2
    rooms = load_rooms()
    channels = watched_channels(settings, rooms)
    if not channels:
        print("no watched channels — extension/rooms.txt has no `on` "
              "Discord rooms (or gateway_reader.channels filtered them "
              "all out). Nothing to hear.")
        return 2
    gw_cfg = settings.get("gateway_reader") or {}
    bridge = BridgeClient(
        gw_cfg.get("bridge_url") or DEFAULT_BRIDGE_URL,
        token=str((settings.get("execution") or {}).get("bridge_token")
                  or ""))
    reader = GatewayReader(
        token, channels, bridge,
        gateway_url=gw_cfg.get("gateway_url") or DEFAULT_GATEWAY_URL)
    print("gateway reader starting — %d channels, dummy account only. "
          "Ctrl+C stops it; the extension carries ingestion either way."
          % len(channels))
    try:
        return asyncio.run(reader.run())
    except KeyboardInterrupt:
        print("gateway reader stopped by hand.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
