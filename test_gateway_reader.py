"""Gateway reader tests — offline, mocked transport, no Discord, no token
ever leaves this file (the fake token below is a test string, and one
test exists to prove it never reaches a log line).

Run: python3 -m pytest test_gateway_reader.py  (or unittest)
"""
import asyncio
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gateway_reader as gr

FAKE_TOKEN = "FAKE-TEST-TOKEN-0000"
CHAN = "829754942817828884"
GUILD = "525113944239767562"


class FakeClock:
    def __init__(self, start=1000.0):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += dt


class FakeBridge:
    def __init__(self):
        self.messages = []
        self.heartbeats = []

    def post_message(self, payload):
        self.messages.append(payload)
        return {"ok": True}

    def post_heartbeat(self, payload):
        self.heartbeats.append(payload)
        return {"ok": True}


class ZeroRng:
    def random(self):
        return 0.0


def make_reader(tmp, bridge=None, clock=None):
    clock = clock or FakeClock()
    logs = []
    reader = gr.GatewayReader(
        FAKE_TOKEN, {CHAN}, bridge or FakeBridge(),
        out_dir=tmp, wall_clock=lambda: 1_700_000_000.0,
        mono_clock=clock, rng=ZeroRng(), log=logs.append)
    return reader, logs, clock


def msg_payload(**over):
    d = {"id": "111", "channel_id": CHAN, "guild_id": GUILD,
         "author": {"id": "42", "username": "ari",
                    "global_name": "KingBeeAri"},
         "member": {"nick": "👑KingBeeAri🐝"},
         "content": "in SPY 650C @ 1.20",
         "timestamp": "2026-12-06T14:30:00.000000+00:00",
         "attachments": [], "embeds": []}
    d.update(over)
    return d


class IdentifyTests(unittest.TestCase):
    def test_identify_shape_and_minimal_intents(self):
        p = gr.build_identify(FAKE_TOKEN)
        self.assertEqual(p["op"], 2)
        self.assertEqual(p["d"]["intents"],
                         (1 << 0) | (1 << 9) | (1 << 15))
        self.assertEqual(p["d"]["intents"], 33281)
        self.assertEqual(p["d"]["token"], FAKE_TOKEN)
        self.assertNotIn("presence", p["d"])

    def test_token_never_logged(self):
        with tempfile.TemporaryDirectory() as tmp:
            reader, logs, _ = make_reader(tmp)
            reply = reader.handle_hello({"heartbeat_interval": 40000})
            self.assertEqual(reply["op"], 2)
            reader.handle_dispatch("READY", {
                "session_id": "s1", "resume_gateway_url": "wss://r",
                "user": {"id": "999", "username": "dummy"}, "guilds": []}, 1)
            reader.handle_message(msg_payload(), "create")
            events = open(os.path.join(
                tmp, "gateway_events.jsonl"), encoding="utf-8").read()
            messages = open(os.path.join(
                tmp, "gateway_messages.jsonl"), encoding="utf-8").read()
            for blob in ("\n".join(logs), events, messages):
                self.assertNotIn(FAKE_TOKEN, blob)
                self.assertNotIn("FAKE-TEST", blob)

    def test_resume_after_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            reader, _, _ = make_reader(tmp)
            reader.session_id = "sess"
            reader.resume_url = "wss://resume.example"
            reader.seq = 77
            reply = reader.handle_hello({"heartbeat_interval": 40000})
            self.assertEqual(reply["op"], 6)
            self.assertEqual(reply["d"]["session_id"], "sess")
            self.assertEqual(reply["d"]["seq"], 77)


class HeartbeatTests(unittest.TestCase):
    def test_jittered_first_beat_and_ack_tracking(self):
        with tempfile.TemporaryDirectory() as tmp:
            reader, _, clock = make_reader(tmp)
            reader.handle_hello({"heartbeat_interval": 10000})
            # ZeroRng → first beat due immediately (interval * 0).
            self.assertTrue(reader.heartbeat_due())
            reader.mark_heartbeat_sent()
            self.assertFalse(reader.missed_ack())
            clock.advance(10.0)
            self.assertTrue(reader.missed_ack())
            reader.handle_ack()
            self.assertFalse(reader.missed_ack())

    def test_backoff_caps(self):
        delay, nxt = gr.next_backoff(1.0, ZeroRng())
        self.assertEqual((delay, nxt), (0.5, 2.0))
        delay, nxt = gr.next_backoff(60.0, ZeroRng())
        self.assertEqual(nxt, 60.0)
        self.assertLessEqual(delay, 60.0)


class CloseCodeTests(unittest.TestCase):
    def test_auth_failure_stops(self):
        action, line = gr.decide_after_close(4004, True)
        self.assertEqual(action, "stop")
        self.assertIn("token rejected — do not retry", line)

    def test_bad_intents_stop(self):
        for code in (4013, 4014):
            self.assertEqual(gr.decide_after_close(code, True)[0], "stop")

    def test_resumable_codes(self):
        for code in (4000, 4001, 4002, 4003, 4005, 4007, 4008, 4009):
            self.assertEqual(gr.decide_after_close(code, True)[0], "resume")
            self.assertEqual(gr.decide_after_close(code, False)[0], "fresh")

    def test_invalid_session_fresh(self):
        self.assertEqual(gr.decide_after_close(4006, True)[0], "fresh")


class MessageShapingTests(unittest.TestCase):
    def test_embed_flatten_mirrors_dom_order(self):
        d = msg_payload(content="", embeds=[{
            "author": {"name": "Bishop's Ideas"},
            "title": "Entry",
            "description": "BTO **SPY** 650c @ 1.20",
            "fields": [{"name": "Stop", "value": "below 640"}],
            "footer": {"text": "#market-bishop • 3:57 PM"}}])
        text = gr.flatten_message(d)
        self.assertTrue(text.startswith("Bishop's Ideas Entry BTO SPY"))
        self.assertIn("Stop below 640", text)
        self.assertTrue(text.endswith("#market-bishop • 3:57 PM"))
        self.assertNotIn("**", text)

    def test_channel_filter_dm_and_self(self):
        with tempfile.TemporaryDirectory() as tmp:
            bridge = FakeBridge()
            reader, _, _ = make_reader(tmp, bridge)
            reader.self_id = "999"
            reader.handle_message(msg_payload(channel_id="123"), "create")
            reader.handle_message(msg_payload(guild_id=None), "create")
            reader.handle_message(msg_payload(
                author={"id": "999", "username": "dummy"}), "create")
            self.assertEqual(bridge.messages, [])
            reader.handle_message(msg_payload(), "create")
            self.assertEqual(len(bridge.messages), 1)
            p = bridge.messages[0]
            self.assertEqual(p["mid"], "111")
            self.assertEqual(p["author"], "👑KingBeeAri🐝")
            self.assertEqual(p["event"], "create")
            self.assertIsInstance(p["postedAt"], int)

    def test_update_and_delete_forward(self):
        with tempfile.TemporaryDirectory() as tmp:
            bridge = FakeBridge()
            reader, _, _ = make_reader(tmp, bridge)
            reader.handle_message(msg_payload(
                content="in SPY 650P @ 1.20",
                edited_timestamp="2026-12-06T14:31:00+00:00"), "update")
            reader.handle_message(
                {"id": "111", "channel_id": CHAN, "guild_id": GUILD},
                "delete")
            self.assertEqual([m["event"] for m in bridge.messages],
                             ["update", "delete"])
            rows = [json.loads(l) for l in open(os.path.join(
                tmp, "gateway_messages.jsonl"), encoding="utf-8")]
            self.assertEqual(rows[0]["edited_timestamp"],
                             "2026-12-06T14:31:00+00:00")
            self.assertIn("content_sha256", rows[0])

    def test_images_only_from_attachments(self):
        d = msg_payload(attachments=[
            {"filename": "chart.png", "url": "https://cdn/x.png",
             "content_type": "image/png"},
            {"filename": "notes.txt", "url": "https://cdn/x.txt",
             "content_type": "text/plain"}],
            embeds=[{"image": {"url": "https://cdn/preview.png"}}])
        self.assertEqual(gr.image_urls(d), ["https://cdn/x.png"])


class RoomsTests(unittest.TestCase):
    def test_parse_rooms_on_discord_only(self):
        text = ("# comment\n"
                "111|https://discord.com/channels/9/111|A|G|on\n"
                "222|https://discord.com/channels/9/222|B|G|off\n"
                "whop:x|https://whop.com/x|W|G|on\n"
                "333|https://discord.com/channels/8/333|C|G|lapsed\n")
        rooms = gr.parse_rooms(text)
        self.assertEqual([r["id"] for r in rooms], ["111"])
        self.assertEqual(rooms[0]["guild_id"], "9")

    def test_real_rooms_file(self):
        rooms = gr.load_rooms()
        self.assertGreaterEqual(len(rooms), 30)
        for r in rooms:
            self.assertTrue(r["id"].isdigit())
            self.assertTrue(r["guild_id"])


class ConfigTests(unittest.TestCase):
    def test_token_sources(self):
        self.assertEqual(gr.load_token({}, {"DISCORD_GATEWAY_TOKEN": "e"}),
                         "e")
        self.assertEqual(gr.load_token(
            {"gateway_reader": {"token": "s"}}, {}), "s")
        self.assertEqual(gr.load_token({}, {}), "")

    def test_enabled_env_overrides(self):
        s = {"gateway_reader": {"enabled": False}}
        self.assertFalse(gr.reader_enabled(s, {}))
        self.assertTrue(gr.reader_enabled(
            s, {"GATEWAY_READER_ENABLED": "1"}))
        s2 = {"gateway_reader": {"enabled": True}}
        self.assertFalse(gr.reader_enabled(
            s2, {"GATEWAY_READER_ENABLED": "0"}))

    def test_main_missing_token_exits_clean(self):
        orig = gr.load_settings
        gr.load_settings = lambda path=None: {
            "gateway_reader": {"enabled": True}}
        try:
            out = io.StringIO()
            with redirect_stdout(out):
                rc = gr.main([])
            self.assertEqual(rc, 2)
            self.assertIn("DISCORD_GATEWAY_TOKEN", out.getvalue())
            self.assertIn("DUMMY", out.getvalue())
        finally:
            gr.load_settings = orig

    def test_main_disabled_exits_clean(self):
        orig = gr.load_settings
        gr.load_settings = lambda path=None: {}
        try:
            out = io.StringIO()
            with redirect_stdout(out):
                rc = gr.main([])
            self.assertEqual(rc, 2)
            self.assertIn("OFF", out.getvalue())
        finally:
            gr.load_settings = orig


class ScriptedTransport:
    """Plays a script of inbound frames; records outbound ones."""

    def __init__(self, script):
        self.script = list(script)
        self.sent = []
        self.closed_code = None

    async def connect(self, url):
        self.url = url

    async def send(self, text):
        self.sent.append(json.loads(text))

    async def recv(self):
        if not self.script:
            raise gr.TransportClosed(4004, "script end")
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return json.dumps(item)

    async def close(self, code=1000):
        self.closed_code = code


class SessionTests(unittest.TestCase):
    def test_full_session_resume_then_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            bridge = FakeBridge()
            transports = []

            def factory():
                if not transports:
                    t = ScriptedTransport([
                        {"op": 10, "d": {"heartbeat_interval": 60000}},
                        {"op": 0, "t": "READY", "s": 1, "d": {
                            "session_id": "sess-1",
                            "resume_gateway_url": "wss://resume.example",
                            "user": {"id": "999", "username": "dummy"},
                            "guilds": []}},
                        {"op": 0, "t": "MESSAGE_CREATE", "s": 2,
                         "d": msg_payload()},
                        gr.TransportClosed(4000, "drop"),
                    ])
                else:
                    t = ScriptedTransport([
                        {"op": 10, "d": {"heartbeat_interval": 60000}},
                        {"op": 0, "t": "RESUMED", "s": 3, "d": {}},
                        gr.TransportClosed(4004, "auth"),
                    ])
                transports.append(t)
                return t

            clock = FakeClock()
            reader = gr.GatewayReader(
                FAKE_TOKEN, {CHAN}, bridge, transport_factory=factory,
                out_dir=tmp, wall_clock=lambda: 1_700_000_000.0,
                mono_clock=clock, rng=ZeroRng(), log=lambda line: None)
            rc = asyncio.run(reader.run())
            self.assertEqual(rc, 0)
            self.assertTrue(reader.stopped)
            self.assertIn("token rejected", reader.stop_reason)
            # Session 1 identified; session 2 resumed with the same seq.
            self.assertEqual(transports[0].sent[0]["op"], 2)
            self.assertEqual(transports[1].sent[0]["op"], 6)
            self.assertEqual(transports[1].sent[0]["d"]["seq"], 2)
            self.assertEqual(len(bridge.messages), 1)
            self.assertTrue(any(h["connected"]
                                for h in bridge.heartbeats))


if __name__ == "__main__":
    unittest.main()
