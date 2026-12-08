"""Bridge audit-fix tests (12/6/2026) — offline, Webull never touched.

Covers the bridge batch: H5 entry-state guard, H11 coid dedupe for
exits, M5 unconfirmed-close retry, M12 self-update dirty refusal,
M13 stop_pct sync, H8 per-contract flatten, F-S4 keep-alive + L4
order-body cap, E-S1 /read cache, E-S6 journal mtime cache.

Run: python3 -m unittest test_bridge_audit -v
"""
import http.client
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import uuid
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bridge
import positions


class EntryStateRefusalTests(unittest.TestCase):
    def test_working_refuses_open_and_add(self):
        self.assertIsNotNone(
            bridge._entry_state_refusal("OPEN", positions.WORKING))
        self.assertIsNotNone(
            bridge._entry_state_refusal("ADD", positions.WORKING))

    def test_filled_refuses_open_allows_add(self):
        self.assertIsNotNone(
            bridge._entry_state_refusal("OPEN", positions.FILLED))
        self.assertIsNone(
            bridge._entry_state_refusal("ADD", positions.FILLED))

    def test_done_and_missing_states_allow_entry(self):
        for st in (None, positions.CLOSED, positions.FAILED):
            self.assertIsNone(bridge._entry_state_refusal("OPEN", st))
            self.assertIsNone(bridge._entry_state_refusal("ADD", st))

    def test_exits_never_refused_by_entry_guard(self):
        for act in ("CLOSE", "TRIM", "STOPMOVE", "RETRACT"):
            self.assertIsNone(
                bridge._entry_state_refusal(act, positions.WORKING))
            self.assertIsNone(
                bridge._entry_state_refusal(act, positions.FILLED))


class CoidDedupeTests(unittest.TestCase):
    def test_trim_retry_replays_first_result(self):
        calls = []

        def fake_impl(order):
            calls.append(order.get("action"))
            return (True, "sold 1")

        coid = "audit-" + uuid.uuid4().hex
        order = {"action": "TRIM", "symbol": "SPY", "coid": coid}
        with mock.patch.object(bridge, "_place_impl", fake_impl), \
                mock.patch.object(bridge.index_mirror, "record",
                                  lambda *a, **k: None), \
                mock.patch.object(bridge, "note", lambda *a: None):
            first = bridge.place(dict(order))
            second = bridge.place(dict(order))
        self.assertEqual(first, (True, "sold 1"))
        self.assertEqual(second, first)
        self.assertEqual(calls, ["TRIM"])   # the retry never re-sold

    def test_close_retry_replays_first_result(self):
        calls = []

        def fake_impl(order):
            calls.append(order.get("action"))
            return (True, "closed")

        coid = "audit-" + uuid.uuid4().hex
        order = {"action": "CLOSE", "symbol": "SPY", "coid": coid}
        with mock.patch.object(bridge, "_place_impl", fake_impl), \
                mock.patch.object(bridge.index_mirror, "record",
                                  lambda *a, **k: None), \
                mock.patch.object(bridge, "note", lambda *a: None):
            bridge.place(dict(order))
            bridge.place(dict(order))
        self.assertEqual(calls, ["CLOSE"])


class ReadCacheTests(unittest.TestCase):
    def setUp(self):
        bridge._READ_CACHE.clear()
        self.reads = 0
        self.mode = "ok"
        fake = SimpleNamespace()
        fake.signal_available = lambda cfg: True

        def read_signal(text, allowed, cfg):
            self.reads += 1
            if self.mode == "provider_error":
                return {"_error": "HTTP 500"}
            return {"_provider": "muse", "_model": "muse-spark-1.3",
                    "ticker": "SPY"}

        def judge(read, text, allowed):
            if self.mode == "provider_error":
                return (False, "provider error", {})
            if self.mode == "judge_reject":
                return (False, "strike not in message", {})
            return (True, "", {"confidence": 0.9, "ticker": "SPY"})

        fake.read_signal = read_signal
        fake.judge = judge
        fake.canonical = lambda cleaned: "BTO SPY 650C"
        self._patch = mock.patch.dict(sys.modules, {"ai_reader": fake})
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        bridge._READ_CACHE.clear()

    def test_identical_text_reads_once(self):
        a = bridge._ai_signal_core("BTO SPY 650c @ 1.20")
        b = bridge._ai_signal_core("BTO SPY 650c @ 1.20")
        self.assertTrue(a["ok"])
        self.assertEqual(b["canonical"], "BTO SPY 650C")
        self.assertEqual(self.reads, 1)

    def test_different_text_reads_again(self):
        bridge._ai_signal_core("BTO SPY 650c @ 1.20")
        bridge._ai_signal_core("BTO QQQ 600c @ 2.00")
        self.assertEqual(self.reads, 2)

    def test_provider_error_not_cached(self):
        self.mode = "provider_error"
        bridge._ai_signal_core("BTO SPY 650c @ 1.20")
        bridge._ai_signal_core("BTO SPY 650c @ 1.20")
        self.assertEqual(self.reads, 2)

    def test_judge_rejection_cached(self):
        self.mode = "judge_reject"
        bridge._ai_signal_core("BTO SPY 650c @ 1.20")
        bridge._ai_signal_core("BTO SPY 650c @ 1.20")
        self.assertEqual(self.reads, 1)


class StrategyNumbersTests(unittest.TestCase):
    def test_apply_syncs_stop_pct_everywhere(self):
        book = SimpleNamespace(stop_pct=20.0)
        client = SimpleNamespace(stop_pct=20.0)
        old_cfg = bridge.CFG.get("strategy")
        old_tiers = bridge._rt.TIERS
        try:
            bridge.CFG["strategy"] = {
                "enabled": True, "stop_loss_pct": 5,
                "ratchet_arm_pct": 3, "ratchet_rung_pct": 5}
            with mock.patch.object(bridge, "BOOK", book), \
                    mock.patch.object(bridge, "WB", client), \
                    mock.patch.object(bridge, "WB_PAPER", None), \
                    mock.patch.object(bridge, "WB_LIVE", None), \
                    mock.patch.object(bridge, "WB_EXTRA", []):
                bridge.apply_strategy_numbers()
            self.assertEqual(book.stop_pct, 5.0)
            self.assertEqual(client.stop_pct, 5.0)
            self.assertEqual(bridge._rt.TIERS, ((None, (3.0, 0.0, 5.0)),))
        finally:
            bridge.CFG["strategy"] = old_cfg
            bridge._rt.TIERS = old_tiers


class SelfUpdateDirtyTests(unittest.TestCase):
    def test_dirty_tree_refuses_before_reset(self):
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            if cmd[:2] == ["git", "rev-parse"]:
                return SimpleNamespace(returncode=0, stdout="abc123\n",
                                       stderr="")
            if cmd[:2] == ["git", "status"]:
                return SimpleNamespace(returncode=0,
                                       stdout=" M bridge.py\n", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        h = bridge.Handler.__new__(bridge.Handler)
        captured = {}
        h._json = lambda code, obj: captured.update(code=code, obj=obj)
        with mock.patch("subprocess.run", fake_run):
            h._self_update()
        self.assertFalse(captured["obj"]["ok"])
        self.assertIn("uncommitted", captured["obj"]["message"])
        self.assertFalse(any(c[:2] == ["git", "reset"] for c in calls))


class FakeBook:
    def __init__(self, pos):
        self._pos = pos
        self.finished = []
        self.released = []
        self.dropped = []
        self.sold = []
        self.quotes = None
        self.sell_results = {}      # strike -> (ok, px)

    def claim(self, key):
        p = self._pos.get(key)
        if not p or p.get("state") != positions.FILLED or p.get("closing"):
            return False
        p["closing"] = True
        return True

    def finish(self, key, state, why, price=None):
        self.finished.append((key, state, price))
        p = self._pos.get(key)
        if p:
            p["state"] = state
            p["qty"] = 0

    def release(self, key):
        self.released.append(key)
        p = self._pos.get(key)
        if p:
            p["closing"] = False

    def cancel_entry(self, key, why):
        p = self._pos.get(key)
        if p:
            p["state"] = positions.CLOSED
        return 0

    def info(self, key):
        return dict(self._pos.get(key) or {})

    def state_of(self, key):
        p = self._pos.get(key)
        return p.get("state") if p else None

    def qty_of(self, key):
        p = self._pos.get(key)
        return int(p.get("qty") or 0) if p else 0

    def force_drop_key(self, key, why=""):
        self.dropped.append(key)
        self._pos.pop(key, None)
        return True

    def _sell_confirmed(self, wb, key, occ, sym, side, strike, expiry,
                        qty, ref):
        self.sold.append((key, strike, qty))
        return self.sell_results.get(strike, (True, 1.50))

    def halt_futures(self, key, reason, cid=None):
        self.halts = getattr(self, "halts", [])
        self.halts.append((key, reason, cid))

    def arm_futures_stop(self, key):
        self.armed = getattr(self, "armed", [])
        self.armed.append(key)


class FakeWB:
    def __init__(self, rows):
        self._rows = rows
        self.last_read_ok = True
        self.sell_calls = []

    def positions(self):
        return list(self._rows)

    def sell(self, sym, side, strike, expiry, qty, ref_price=None):
        self.sell_calls.append((sym, strike, qty))
        return {"order_id": "OID1"}

    def order_status(self, oid):
        return ("filled", 1, 1.25)

    def cancel(self, oid):
        return True


def _pos(strike, state=positions.FILLED, qty=1):
    return {"symbol": "SPY", "side": "CALLS", "strike": strike,
            "expiry": "2026-12-12", "state": state, "qty": qty,
            "live": True, "fill": 1.20}


def _row(strike, qty=1):
    return {"symbol": "SPY", "side": "CALLS", "strike": strike,
            "expiry": "2026-12-12", "qty": qty, "last": 1.30}


class FlattenTests(unittest.TestCase):
    def _run(self, book, wb, sym="SPY"):
        h = bridge.Handler.__new__(bridge.Handler)
        body = json.dumps({"symbol": sym, "live": True}).encode()
        h.headers = {"Content-Length": str(len(body))}
        h.rfile = io.BytesIO(body)
        captured = {}
        h._json = lambda code, obj: captured.update(code=code, obj=obj)
        with mock.patch.object(bridge, "BOOK", book), \
                mock.patch.object(bridge, "WB_LIVE", wb), \
                mock.patch.object(bridge, "WB_PAPER", None), \
                mock.patch.object(bridge, "WB", wb), \
                mock.patch.object(bridge, "WB_EXTRA", []), \
                mock.patch.object(bridge, "note", lambda *a: None):
            h._flatten()
        return captured["obj"]

    def test_per_contract_finish_only_confirmed(self):
        book = FakeBook({"a|SPY": _pos(650), "b|SPY": _pos(655)})
        book.sell_results = {650: (True, 1.50), 655: (False, None)}
        wb = FakeWB([_row(650), _row(655)])
        out = self._run(book, wb)
        self.assertFalse(out["ok"])
        self.assertEqual([k for k, _, _ in book.finished], ["a|SPY"])
        self.assertEqual(book.released, ["b|SPY"])
        self.assertEqual(book.dropped, [])
        self.assertIn("not confirmed", out["message"])

    def test_proven_flat_clears_book_without_sell(self):
        book = FakeBook({"a|SPY": _pos(650)})
        wb = FakeWB([])
        out = self._run(book, wb)
        self.assertTrue(out["ok"])
        self.assertEqual(book.sold, [])
        self.assertEqual([k for k, _, _ in book.finished], ["a|SPY"])
        self.assertIn("already flat", out["message"])

    def test_working_bid_pulled(self):
        book = FakeBook({"a|SPY": _pos(650, state=positions.WORKING,
                                       qty=0)})
        wb = FakeWB([])
        out = self._run(book, wb)
        self.assertTrue(out["ok"])
        self.assertIn("bid pulled", out["message"])

    def test_a_futures_position_flattens_through_its_broker_stop(self):
        # 12/7 wiring: the options-account read shows no MES row, which
        # the options path would read as "proven flat" and book-close a
        # position Webull still holds. Futures must exit through
        # webull_futures.execute — replace the resting stop to MARKET.
        import webull_futures as wf
        payload = wf.protective_stop_order("MESZ6", "LONG", 1, 7000, 6975,
                                           "sniperstopFLAT1")
        p = {"symbol": "MES", "kind": "future", "state": positions.FILLED,
             "qty": 1, "live": True, "direction": 1, "fill": 7000.0,
             "fut_contract": "MESZ6", "fut_entry_cid": "sniperentryFLAT1",
             "fut_stop_payload": payload, "fut_stop_state": "working"}
        book = FakeBook({"room|MES": p})
        wb = FakeWB([])
        wb.futures_account_id = "F1"
        state = {"replaced": False}
        api = mock.Mock()

        def detail(account, cid):
            row = dict(payload, status="SUBMITTED")
            if state["replaced"]:
                row = dict(row, order_type="MARKET", status="FILLED",
                           avg_fill_price="6975.00")
            return mock.Mock(status_code=200,
                             **{"json.return_value": {"orders": [row]}})

        def replace(account, orders):
            state["replaced"] = True
            return mock.Mock(status_code=200)

        api.get_order_detail.side_effect = detail
        api.replace_order.side_effect = replace
        wb.trade = mock.Mock(order_v3=api)
        with mock.patch.object(wf, "front_month", return_value="MESZ6"):
            out = self._run(book, wb, sym="MES")
        self.assertTrue(out["ok"], out)
        api.replace_order.assert_called_once()
        api.place_order.assert_not_called()
        self.assertEqual(book.sold, [])            # options sell never used
        self.assertEqual(book.dropped, [])
        self.assertEqual(book.finished,
                         [("room|MES", positions.CLOSED, 6975.0)])
        self.assertEqual(book.sold, [])

    def test_unbooked_broker_row_sold_confirmed(self):
        book = FakeBook({})
        wb = FakeWB([_row(650)])
        out = self._run(book, wb)
        self.assertTrue(out["ok"])
        self.assertEqual(wb.sell_calls, [("SPY", 650, 1)])
        self.assertIn("wasn't on the book", out["message"])


class PullbackRetryTests(unittest.TestCase):
    def _pb(self, close_fn, position_fn):
        from pullback import Pullback
        return Pullback(lambda s: 700.0, lambda o: (True, "bought"),
                        close_fn, lambda s: None,
                        timeout_seconds=30, poll_seconds=0.01,
                        entry_poll_seconds=0.01,
                        position_fn=position_fn)

    def test_unconfirmed_close_retries_while_filled(self):
        closes = []

        def close_fn(order, why):
            closes.append(why)
            if len(closes) == 1:
                return (False, "UNCONFIRMED-CLOSE: still holding")
            return (True, "sold")

        pb = self._pb(close_fn, lambda o: {
            "state": "filled", "qty": 1, "sent_at": 1, "occ": "X"})
        pb._manage_exit({"symbol": "SPY"}, "SPY", "CALLS", 752.0,
                        generation=(1, "X"))
        self.assertEqual(len(closes), 2)

    def test_stands_down_when_position_gone_after_failed_close(self):
        closes = []
        seen = []

        def close_fn(order, why):
            closes.append(why)
            return (False, "UNCONFIRMED-CLOSE: still holding")

        def position_fn(o):
            seen.append(1)
            if len(seen) == 1:
                return {"state": "filled", "qty": 1,
                        "sent_at": 1, "occ": "X"}
            return {"state": "closed", "qty": 0,
                    "sent_at": 1, "occ": "X"}

        pb = self._pb(close_fn, position_fn)
        pb._manage_exit({"symbol": "SPY"}, "SPY", "CALLS", 752.0,
                        generation=(1, "X"))
        self.assertEqual(len(closes), 1)


class JournalCacheTests(unittest.TestCase):
    def test_mtime_cache_serves_unchanged_days(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "2026-12-01.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"date": "2026-12-01",
                       "table": [{"symbol": "SPY"}]}, f)
        st = os.stat(path)
        bridge._JOURNAL_DAY_CACHE.clear()
        with mock.patch.object(bridge, "DAYS", tmp):
            rows = bridge._journal_all_rows()
            self.assertEqual(rows[0][1]["symbol"], "SPY")
            # Same size, same mtime: the cache must serve the old parse.
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"date": "2026-12-01",
                           "table": [{"symbol": "QQQ"}]}, f)
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
            rows = bridge._journal_all_rows()
            self.assertEqual(rows[0][1]["symbol"], "SPY")
            # A real mtime change re-reads.
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
            rows = bridge._journal_all_rows()
            self.assertEqual(rows[0][1]["symbol"], "QQQ")
        bridge._JOURNAL_DAY_CACHE.clear()


class KeepAliveTests(unittest.TestCase):
    def test_keepalive_and_order_cap(self):
        if os.path.exists(os.path.join(bridge.HERE, "STOP")) or \
                os.path.exists(os.path.join(bridge.HERE, "STOP.txt")):
            self.skipTest("STOP file present in repo dir")
        server = ThreadingHTTPServer(("127.0.0.1", 0), bridge.Handler)
        port = server.server_address[1]
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port,
                                              timeout=10)
            conn.request("POST", "/whopalive", body=b"{}",
                         headers={"Content-Type": "application/json"})
            r1 = conn.getresponse()
            r1.read()
            self.assertEqual(r1.status, 200)
            self.assertFalse(r1.will_close)
            conn.request("POST", "/whopalive", body=b"{}",
                         headers={"Content-Type": "application/json"})
            r2 = conn.getresponse()
            r2.read()
            self.assertEqual(r2.status, 200)
            conn.request("POST", "/", body=b"x" * (300 * 1024),
                         headers={"Content-Type": "application/json"})
            r3 = conn.getresponse()
            r3.read()
            self.assertEqual(r3.status, 413)
            conn.close()
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
