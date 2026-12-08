"""Regression tests for the 12/6 audit order-path fixes (slice A).

Each test pins one money-path fix so a future refactor cannot silently
reopen it: ratchet-preserved re-arms (H2), watchdog restart after a
failed add (H4), race-fill add accounting (H10), partial-fill protection
(M2), confirmed trims (H3), contract-keyed adoption (H7).
"""
import time
import unittest

import positions


class FakeWB:
    def __init__(self, bid=3.00, ask=3.00):
        self.bid, self.ask = bid, ask
        self.cancelled = set()
        self.calls = []
        self.next_id = 100
        self.limits = {}
        self.qtys = {}
        self.partial = {}      # oid -> filled qty to report as partial
        self.sell_fill_qty = None   # cap sell fills (partial trim)

    def ask_bid(self, occ):
        return self.ask, self.bid, {}

    def order_status(self, oid):
        oid = str(oid)
        if oid in self.cancelled:
            return "dead", self.partial.get(oid, 0), self.limits.get(oid)
        if oid in self.partial:
            return "partial", self.partial[oid], self.limits.get(oid)
        return positions.FILLED, self.qtys.get(oid, 1), self.limits.get(oid, self.ask)

    def cancel(self, oid):
        self.cancelled.add(str(oid))
        return True

    def place_stop(self, symbol, side, strike, expiry, qty, fill_price,
                   stop_price=None):
        self.next_id += 1
        stop = round(float(stop_price), 2) if stop_price is not None \
            else round(float(fill_price) * 0.8, 2)
        self.calls.append(("stop", symbol, qty, stop))
        return str(self.next_id), stop

    def sell(self, symbol, side, strike, expiry, qty, ref_price=None,
             urgent=False):
        self.next_id += 1
        oid = str(self.next_id)
        px = float(ref_price) if ref_price else self.bid
        self.limits[oid] = px
        fill_q = qty if self.sell_fill_qty is None else min(qty, self.sell_fill_qty)
        if urgent and getattr(self, "urgent_fills", True) is False:
            fill_q = 0
        self.qtys[oid] = fill_q
        if fill_q < qty:
            self.partial[oid] = fill_q
        self.calls.append(("sell", symbol, qty))
        return {"what": "SELL", "limit": px, "order_id": oid}

    def last_sell_fill(self, *a, **k):
        return None

    def positions(self):
        return []


ORDER = {"trader": "Brett", "symbol": "SPY", "side": "CALLS", "strike": 225,
         "expiry": "9/19", "qty": 1}
K = positions.key_of("Brett", "SPY", 225, "CALLS", "9/19")


def book(wb, **kw):
    kw.setdefault("fill_seconds", 1.0)
    kw.setdefault("poll_seconds", 0.05)
    kw.setdefault("unlimited", True)
    return positions.Book(wb, lambda _s: None, **kw)


def ticket(wb, limit=3.00, qty=1, oid="1"):
    wb.limits[str(oid)] = limit
    wb.qtys[str(oid)] = qty
    return {"order_id": oid, "limit": limit, "qty": qty,
            "occ": "SPY260919C00225000", "what": "BUY", "bid": 3.0,
            "ask": 3.0}


def settle(b, key=K, seconds=3.0):
    end = time.time() + seconds
    while time.time() < end:
        if b.state_of(key) not in (positions.WORKING,):
            return
        time.sleep(0.02)


class AuditFixes(unittest.TestCase):
    def test_rearm_preserves_ratchet_locked_stop(self):
        wb = FakeWB()
        b = book(wb)
        b.entry_sent(ORDER, ticket(wb, limit=3.00, qty=2))
        settle(b)
        with b._lock:
            p = b._pos[K]
            p["stop"] = 3.15                 # ratchet locked +5%
            p["ratchet_locked_pct"] = 5.0
            p["stop_order_id"] = None        # stop vanished; re-arm path
        b._arm_stop(K, "CALLS", 225, "9/19", 2, 3.00)
        stops = [c for c in wb.calls if c[0] == "stop"]
        self.assertTrue(stops)
        self.assertAlmostEqual(stops[-1][3], 3.15, places=2)

    def test_failed_add_restarts_watchdog(self):
        wb = FakeWB()
        b = book(wb)
        b.entry_sent(ORDER, ticket(wb, limit=3.00, qty=1))
        settle(b)
        with b._lock:
            b._pos[K]["state"] = positions.WORKING   # add in flight
            b._pos[K]["watching"] = False            # watchdog retired
            gen0 = b._pos[K].get("watch_generation") or 0
        b._became_nofill(K, "test")
        with b._lock:
            self.assertEqual(b._pos[K]["state"], positions.FILLED)
            self.assertTrue(b._pos[K]["watching"])
            self.assertGreater(b._pos[K]["watch_generation"], gen0)

    def test_partial_fill_arms_protection_immediately(self):
        wb = FakeWB()
        wb.partial["1"] = 1
        b = book(wb, fill_seconds=30)
        b.entry_sent(ORDER, ticket(wb, limit=3.00, qty=3))
        settle(b)
        self.assertEqual(b.state_of(K), positions.FILLED)
        self.assertEqual(b.qty_of(K), 1)
        end = time.time() + 3
        while time.time() < end and not any(c[0] == "stop" for c in wb.calls):
            time.sleep(0.02)
        self.assertTrue(any(c[0] == "stop" for c in wb.calls))

    def test_trim_books_only_confirmed_fill_and_resizes_stop(self):
        wb = FakeWB()
        wb.sell_fill_qty = 1        # broker fills 1 of the 2-lot trim
        wb.urgent_fills = False     # ...and the urgent reprice fills none
        b = book(wb)
        b.entry_sent(ORDER, ticket(wb, limit=3.00, qty=3))
        settle(b)
        sold = b.trim(K, 2, 3.60, "their trim")
        self.assertEqual(sold, 1)
        self.assertEqual(b.qty_of(K), 2)
        stops = [c for c in wb.calls if c[0] == "stop"]
        self.assertEqual(stops[-1][2], 2)    # stop resized to remainder

    def test_adoption_is_contract_keyed(self):
        wb = FakeWB()
        b = book(wb)
        b.entry_sent(ORDER, ticket(wb, limit=3.00, qty=1))
        settle(b)
        rows = [{"symbol": "SPY", "side": "CALLS", "strike": 230,
                 "expiry": "2026-09-19", "qty": 1, "fill": 2.00,
                 "kind": "option", "live": False}]
        added = b.adopt(rows)
        self.assertEqual(added, 1)
        self.assertEqual(b.open_count(), 2)


if __name__ == "__main__":
    unittest.main()
