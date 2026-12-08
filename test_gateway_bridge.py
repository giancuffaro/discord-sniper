"""Gateway bridge-arbitration tests — offline, Webull never touched.

The order path is captured at process_order (the exact function both
paths fire through), the parser is the REAL production parser via node
when available, and the AI lane is stubbed at its core seam. What is
being proven: one registry, first arrival trades, second is dropped —
in both directions — plus the kill switch, the stale gate, the
confidence hold, edit-as-revision, and the failover log.

Run: python3 -m pytest test_gateway_bridge.py  (or unittest)
"""
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bridge

CHAN = "829754942817828884"      # Honeydrip daytrades (on)
GUILD = "525113944239767562"
READONLY_CHAN = "1315502322985603082"   # Chika Alerts (pivot, readonly)


def gw_body(mid="9001", text="BTO $SPY 650c 12/12 @ 1.20", age_s=5,
            event="create", chan=CHAN, **over):
    now_ms = int(time.time() * 1000)
    body = {"mid": mid, "channelId": chan, "guildId": GUILD,
            "author": "Ari", "text": text,
            "postedAt": now_ms - int(age_s * 1000),
            "receivedAt": now_ms, "images": [], "event": event,
            "reply": False}
    body.update(over)
    return body


class GatewayBridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.orders = []
        self.notes = []
        self._patches = [
            mock.patch.object(bridge, "_GW_COMPARE",
                              os.path.join(self.tmp, "path_compare.jsonl")),
            mock.patch.object(bridge, "_gw_enabled", lambda: True),
            mock.patch.object(bridge, "_gw_ai_verify",
                              lambda text, sig: True),
            mock.patch.object(bridge, "note", self.notes.append),
            mock.patch.object(bridge, "process_order",
                              self._capture_order),
        ]
        for p in self._patches:
            p.start()
        bridge._GW_SEEN.clear()
        bridge._GW_ECHOES.clear()
        bridge._GW_LOADED.clear()
        bridge._GW_LASTCALL.clear()
        bridge._GW_ROOM_LIVE_OBS.clear()
        bridge._GW_STATE.update({"last_heartbeat": 0.0, "connected": False,
                                 "connected_at": 0.0, "outage": False,
                                 "ever": False})
        try:
            import jsparse
            self.node_ok = jsparse.node_available()
        except Exception:
            self.node_ok = False

    def tearDown(self):
        for p in self._patches:
            p.stop()

    def _capture_order(self, order):
        self.orders.append(dict(order))
        return (200, "ok")

    def compare_rows(self):
        path = os.path.join(self.tmp, "path_compare.jsonl")
        if not os.path.exists(path):
            return []
        return [json.loads(l) for l in open(path, encoding="utf-8")]

    def need_node(self):
        if not self.node_ok:
            self.skipTest("node not available for the production parser")

    # -- the core arbitration ------------------------------------------
    def test_gateway_alert_fires_once_with_source_tag(self):
        self.need_node()
        status, payload = bridge.gateway_intake(gw_body())
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"], payload)
        self.assertEqual(len(self.orders), 1)
        order = self.orders[0]
        self.assertEqual(order["source"], "gateway")
        self.assertEqual(order["message_id"], "9001")
        self.assertEqual(order["symbol"], "SPY")
        self.assertEqual(order["action"], "OPEN")
        self.assertTrue(order["coid"].startswith("g"))
        rows = self.compare_rows()
        self.assertEqual(rows[-1]["outcome"], "fired")
        self.assertEqual(rows[-1]["path"], "gateway")

    def test_gateway_then_extension_second_dropped(self):
        self.need_node()
        bridge.gateway_intake(gw_body())
        self.assertEqual(len(self.orders), 1)
        ext_order = {"message_id": "9001",
                     "raw": "BTO $SPY 650c 12/12 @ 1.20",
                     "action": "OPEN", "symbol": "SPY", "trader": "Ari",
                     "room": "Honeydrip daytrades", "live": True}
        won, _ = bridge._gw_extension_claim(ext_order)
        self.assertFalse(won)

    def test_extension_then_gateway_second_dropped(self):
        self.need_node()
        ext_order = {"message_id": "9002",
                     "raw": "BTO $SPY 650c 12/12 @ 1.20",
                     "action": "OPEN", "symbol": "SPY", "trader": "Ari",
                     "room": "Honeydrip daytrades", "live": True,
                     "limit": 1.20, "side": "CALLS", "strike": 650,
                     "expiry": "12/12"}
        won, _ = bridge._gw_extension_claim(ext_order)
        self.assertTrue(won)
        status, payload = bridge.gateway_intake(gw_body(mid="9002"))
        self.assertEqual(payload["why"], "duplicate")
        self.assertEqual(self.orders, [])
        rows = self.compare_rows()
        self.assertEqual(rows[-1]["outcome"], "duplicate")

    def test_sibling_leg_not_dropped(self):
        self.need_node()
        bridge.gateway_intake(gw_body(mid="9003"))
        ext_sibling = {"message_id": "9003",
                       "raw": "BTO $SPY 650c 12/12 @ 1.20",
                       "sibling": True, "action": "OPEN"}
        won, _ = bridge._gw_extension_claim(ext_sibling)
        self.assertTrue(won)

    def test_voice_order_outside_registry(self):
        won, _ = bridge._gw_extension_claim(
            {"message_id": "", "action": "OPEN", "symbol": "SPY"})
        self.assertTrue(won)

    # -- gates ----------------------------------------------------------
    def test_kill_switch_rejects_instantly(self):
        with mock.patch.object(bridge, "_gw_enabled", lambda: False):
            status, payload = bridge.gateway_intake(gw_body())
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"ok": False, "why": "gateway disabled"})
        self.assertEqual(self.orders, [])
        self.assertEqual(self.compare_rows()[-1]["outcome"], "disabled")

    def test_stale_entry_refused(self):
        self.need_node()
        status, payload = bridge.gateway_intake(gw_body(age_s=240))
        self.assertEqual(payload["why"], "stale entry refused")
        self.assertEqual(self.orders, [])
        self.assertTrue(any("stale" in n for n in self.notes))

    def test_backfill_comparison_only(self):
        self.need_node()
        bridge._GW_STATE["connected_at"] = time.time()
        status, payload = bridge.gateway_intake(gw_body(age_s=90))
        self.assertIn("backfill", payload["why"])
        self.assertEqual(self.orders, [])

    def test_low_confidence_ai_read_held(self):
        self.need_node()
        core = {"ok": True, "canonical": "OPEN SPY 650C 12/12 @ 1.20",
                "read": {"confidence": 0.4}, "confidence": 0.4}
        with mock.patch.object(bridge, "_ai_signal_core",
                               lambda text: core):
            status, payload = bridge.gateway_intake(gw_body(
                text="spy 650 calls looking good 1.2 area maybe"))
        self.assertEqual(payload["why"], "AI read held")
        self.assertEqual(self.orders, [])
        self.assertTrue(any("held for review" in n for n in self.notes))

    def test_confident_ai_read_fires(self):
        self.need_node()
        core = {"ok": True, "canonical": "OPEN SPY 650C 12/12 @ 1.20",
                "read": {"confidence": 0.9}, "confidence": 0.9}
        with mock.patch.object(bridge, "_ai_signal_core",
                               lambda text: core):
            status, payload = bridge.gateway_intake(gw_body(
                text="spy 650 calls looking good 1.2 area maybe"))
        self.assertTrue(payload["ok"], payload)
        self.assertEqual(len(self.orders), 1)
        self.assertEqual(self.orders[0]["raw"],
                         "spy 650 calls looking good 1.2 area maybe")

    def test_ai_verify_disagreement_held(self):
        self.need_node()
        with mock.patch.object(bridge, "_gw_ai_verify",
                               lambda text, sig: False):
            status, payload = bridge.gateway_intake(gw_body())
        self.assertEqual(payload["why"], "AI verify held")
        self.assertEqual(self.orders, [])

    def test_room_off_and_unknown_room(self):
        status, payload = bridge.gateway_intake(gw_body(chan="12345"))
        self.assertEqual(payload["why"], "unknown channel")
        off = next(r for r in bridge._gw_rooms()
                   if r["state"] == "off" and r["id"].isdigit())
        status, payload = bridge.gateway_intake(gw_body(chan=off["id"]))
        self.assertEqual(payload["why"], "room off")
        self.assertEqual(self.orders, [])

    def test_reply_refused(self):
        self.need_node()
        status, payload = bridge.gateway_intake(gw_body(reply=True))
        self.assertIn("reply", payload["why"])
        self.assertEqual(self.orders, [])

    def test_readonly_room_never_fires(self):
        self.need_node()
        status, payload = bridge.gateway_intake(gw_body(
            chan=READONLY_CHAN, text="short 195 pivot"))
        self.assertEqual(payload["why"], "read-only room")
        self.assertEqual(self.orders, [])

    def test_exit_ignored_entries_only(self):
        self.need_node()
        status, payload = bridge.gateway_intake(gw_body(
            text="all out of SPY @ 45%"))
        self.assertEqual(payload["why"], "entries only")
        self.assertEqual(self.orders, [])
        self.assertTrue(any("EXIT-IGNORED" in n for n in self.notes))

    def test_chatter_no_fire_no_noise(self):
        self.need_node()
        status, payload = bridge.gateway_intake(gw_body(
            text="great session everyone, see you tomorrow"))
        self.assertEqual(self.orders, [])
        self.assertEqual(self.compare_rows()[-1]["outcome"], "no_fire")

    # -- edits ----------------------------------------------------------
    def test_edit_is_revision_not_duplicate(self):
        self.need_node()
        bridge.gateway_intake(gw_body(mid="9100",
                                      text="BTO $TSLA 357.5c 12/12 @ 1.42"))
        self.assertEqual(len(self.orders), 1)
        # Same message, corrected side — the 9/14 case. Changed text must
        # pass the registry and reach process_order (whose revision check
        # stands the first entry down).
        status, payload = bridge.gateway_intake(gw_body(
            mid="9100", text="BTO $TSLA 357.5p 12/12 @ 1.42",
            event="update"))
        self.assertTrue(payload["ok"], payload)
        self.assertEqual(len(self.orders), 2)
        self.assertEqual(self.orders[1]["side"], "PUTS")
        # The identical text again IS a duplicate.
        status, payload = bridge.gateway_intake(gw_body(
            mid="9100", text="BTO $TSLA 357.5p 12/12 @ 1.42",
            event="update"))
        self.assertEqual(payload["why"], "duplicate")
        self.assertEqual(len(self.orders), 2)

    def test_delete_recorded_never_traded(self):
        status, payload = bridge.gateway_intake(gw_body(event="delete"))
        self.assertTrue(payload["ok"])
        self.assertEqual(self.orders, [])
        self.assertEqual(self.compare_rows()[-1]["outcome"], "deleted")

    # -- two-message shapes ----------------------------------------------
    def test_loading_then_filled(self):
        self.need_node()
        status, payload = bridge.gateway_intake(gw_body(
            mid="9200", text="Loading 205 calls Friday expiration on NVDA"))
        self.assertEqual(payload["why"], "loading remembered")
        self.assertEqual(self.orders, [])
        status, payload = bridge.gateway_intake(gw_body(
            mid="9201", text="Filled 3.95 starters"))
        self.assertTrue(payload["ok"], payload)
        self.assertEqual(len(self.orders), 1)
        self.assertEqual(self.orders[0]["symbol"], "NVDA")
        self.assertEqual(float(self.orders[0]["limit"]), 3.95)

    def test_two_strike_sibling_leg(self):
        self.need_node()
        chan = "1235366372385493074"    # AbTrades Alert Bot (bare)
        status, payload = bridge.gateway_intake(gw_body(
            mid="9300", chan=chan,
            text="$APLD 10/16 30c 2.75 1/4th size $APLD 9/18 30c .9 "
                 "Lotto size"))
        self.assertTrue(payload["ok"], payload)
        self.assertEqual(len(self.orders), 2)
        self.assertFalse(self.orders[0]["sibling"])
        self.assertTrue(self.orders[1]["sibling"])
        self.assertEqual(self.orders[1]["qty"], 1)

    # -- failover ---------------------------------------------------------
    def test_heartbeat_silence_names_failover_once(self):
        bridge._GW_STATE.update({"ever": True, "connected": True,
                                 "last_heartbeat": time.time() - 45,
                                 "outage": False})
        with mock.patch("market_hours.is_open", lambda *a, **k: True):
            self.assertTrue(bridge._gw_failover_check())
            self.assertFalse(bridge._gw_failover_check())  # once per outage
        self.assertTrue(any("GATEWAY SILENT" in n for n in self.notes))
        bridge._gw_heartbeat({"connected": True,
                              "connectedAt": int(time.time() * 1000)})
        self.assertTrue(any("GATEWAY BACK" in n for n in self.notes))
        self.assertFalse(bridge._GW_STATE["outage"])

    def test_no_failover_note_when_market_closed(self):
        bridge._GW_STATE.update({"ever": True,
                                 "last_heartbeat": time.time() - 45})
        with mock.patch("market_hours.is_open", lambda *a, **k: False):
            self.assertFalse(bridge._gw_failover_check())
        self.assertFalse(any("GATEWAY SILENT" in n for n in self.notes))

    # -- registry mechanics -------------------------------------------------
    def test_registry_ttl_and_bound(self):
        now = time.time()
        bridge._GW_SEEN[("old", "h")] = (now - 601, "gateway")
        bridge._gw_prune_locked(now)
        self.assertNotIn(("old", "h"), bridge._GW_SEEN)

    def test_text_normalization_equalizes_paths(self):
        a = bridge._gw_text_hash("BTO **SPY** 650c @ 1.20 @everyone")
        b = bridge._gw_text_hash("bto spy 650c @ 1.20 <@&123456>")
        self.assertEqual(a, b)
        c = bridge._gw_text_hash("BTO SPY 650p @ 1.20 @everyone")
        self.assertNotEqual(a, c)

    def test_room_live_observed_and_override(self):
        room = bridge._gw_room_by_id(CHAN)
        self.assertTrue(bridge._gw_room_live(room))   # default live
        bridge._GW_ROOM_LIVE_OBS[room["label"]] = (False, time.time())
        self.assertFalse(bridge._gw_room_live(room))  # extension said paper
        with mock.patch.object(bridge, "_gw_cfg",
                               lambda: {"testing_channels": [CHAN]}):
            bridge._GW_ROOM_LIVE_OBS[room["label"]] = (True, time.time())
            self.assertFalse(bridge._gw_room_live(room))  # config wins

    def test_testing_room_sizes_five(self):
        self.need_node()
        room = bridge._gw_room_by_id(CHAN)
        bridge._GW_ROOM_LIVE_OBS[room["label"]] = (False, time.time())
        with mock.patch.object(bridge, "_gw_cfg", lambda: {}), \
                mock.patch.dict(bridge.CFG, {"strategy": {"enabled": False}}):
            status, payload = bridge.gateway_intake(gw_body())
        self.assertTrue(payload["ok"], payload)
        self.assertFalse(self.orders[0]["live"])
        self.assertEqual(self.orders[0]["qty"], 5)


if __name__ == "__main__":
    unittest.main()
