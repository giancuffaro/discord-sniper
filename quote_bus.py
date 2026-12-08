"""The quote bus — one batched sweep for every open position, 9/2/26.

THE PROBLEM THIS REPLACES
-------------------------
Today every filled position starts its OWN watchdog thread, and every one of
those threads calls ask_bid() for its own contract on every tick. Six open
positions at a 5-second poll is 6 separate Webull calls every 5 seconds, and
those calls compete with entries, stop placements and the pullback hunter for
the same budget. Turning the poll down to 1 second would have made it SIX
calls a second.

Webull's documented limit is 300 requests per 60 seconds — 5 per second.
The old _pace() spacer slept 150ms between calls, which is 6.67 per second:
ALREADY OVER THE LIMIT. That is where the 8/9 wall of 429s came from, and it
is why polling faster made things worse instead of better.

WHAT THIS DOES INSTEAD
----------------------
1. ONE sweep asks for EVERY open contract in a single call
   (/market-data/options/snapshots/list takes a list of symbols).
   Six positions stop costing six calls and start costing one.
2. A real token bucket sized to the documented limit, with 5% held back.
   Nothing guesses at spacing any more; callers ask for budget and get it.
3. ORDERS OUTRANK QUOTES. A ratchet moving a stop, an entry, a panic exit —
   those take budget ahead of any quote sweep, always. A stop move never
   waits behind a price check again.
4. On a REAL 429 the sweep rate halves for 30 seconds, then walks back up.
   Reads back off. Orders never retry — a retried BUY is a double fill.

WHAT IT COSTS — HONESTLY
------------------------
This is NOT free. Today, 6 positions on a 5-second poll is 1.2 calls/sec.
A 300ms batched sweep is 3.3 calls/sec. That is MORE traffic, not less.

What changes is the shape of the cost:

  * Today  : cost grows with every position you hold. 15 positions at a
             1-second poll would be 15 calls/sec — three times over the limit.
  * Batched: cost is FLAT. One call per sweep whether you hold 2 or 20.

So the win is that freshness stops being something you pay for per position.
Quotes go from 5 seconds stale to ~300ms stale, and holding more positions
no longer makes the watchdog slower or pushes the account into 429s.
"""

import os
import threading
import time

# WHO-SPENDS tell: set QUOTE_BUS_DEBUG_TELL=1 to count Budget.take() callers.
# Off in live use — it walks the stack on the hottest path in the file.
DEBUG_TELL = os.environ.get("QUOTE_BUS_DEBUG_TELL") == "1"

# Webull: 300 requests / 60 seconds. Keep 5% back so a burst of orders never
# pushes the account over and starts the 429 cascade.
LIMIT_REQUESTS = 300
LIMIT_WINDOW = 60.0
SAFETY = 0.95

# How often the sweeper WANTS to run. One batched call per sweep.
# 0.30s = 3.3 calls/sec against a 4.75/sec budget, which leaves ~1.4/sec for
# orders. Tested at 0.25s the bucket ran dry and an entry waited 0.44s behind
# quote sweeps — unacceptable when a fill is racing a room. 0.30s + the
# reserve below keeps order latency under ~50ms.
# CORRECTED 9/2 from Webull's published limits (reference/OPTIONS-BROKER-
# REFERENCE.md): limits are PER ENDPOINT, and the option snapshot endpoint
# is 60 requests / 60 s = ONE call per second, max 20 symbols each. A 0.30s
# sweep was 200 calls/min against a 60/min door — it would have 429'd
# itself within the first minute. 1.05s keeps a hair of slack.
SWEEP_TARGET = 1.05
SWEEP_FLOOR = 1.00          # never faster than the endpoint's 1/s
SWEEP_CEILING = 5.0         # what a fully backed-off bus falls back to

# Tokens the sweeper will NOT touch. Entries, exits and ratchet stop-moves
# draw from this cushion instantly instead of queueing behind price checks.
ORDER_RESERVE = 40.0

BACKOFF_SECONDS = 30.0      # how long a 429 keeps the rate halved
STALE_AFTER = 6.0           # a quote older than this is not a quote


class Budget:
    """Token bucket over the real documented limit, with a priority lane.

    take(1) blocks until there is room. Orders pass priority=True and are
    served first; quote sweeps yield to them.
    """

    def __init__(self, limit=LIMIT_REQUESTS, window=LIMIT_WINDOW,
                 safety=SAFETY):
        self.capacity = max(1.0, float(limit) * float(safety))
        self.window = float(window)
        self.rate = self.capacity / self.window        # tokens per second
        self._tokens = self.capacity
        self._last = time.time()
        self._lock = threading.Lock()
        self._priority_waiting = 0
        self.rejections = 0                            # real 429s seen

    def _refill(self):
        now = time.time()
        self._tokens = min(self.capacity,
                           self._tokens + (now - self._last) * self.rate)
        self._last = now

    def take(self, n=1, priority=False, timeout=10.0, reserve=0.0):
        """Spend n requests' worth of budget. True if granted.

        reserve is a floor a NON-priority caller will not dip below, so the
        quote sweeper can never drain the bucket that an entry or a ratchet
        stop-move needs a moment later. Priority callers ignore it.
        """
        deadline = time.time() + float(timeout)
        floor = 0.0 if priority else float(reserve)
        # WHO-SPENDS tell: count takes and remember the callers (DEBUG_TELL only).
        if DEBUG_TELL:
            try:
                import traceback as _tb
                self.takes = getattr(self, "takes", 0) + 1
                _fr = _tb.extract_stack(limit=4)
                _who = "<".join(f.name for f in _fr[:-1])
                _c = self.__dict__.setdefault("callers", {})
                _c[_who] = _c.get(_who, 0) + 1
            except Exception:                                # noqa: BLE001
                pass
        if priority:
            with self._lock:
                self._priority_waiting += 1
        try:
            while True:
                with self._lock:
                    self._refill()
                    # A quote sweep stands aside while an order is waiting.
                    clear = priority or self._priority_waiting == 0
                    need = n + floor
                    if clear and self._tokens >= need:
                        self._tokens -= n
                        return True
                    deficit = need - self._tokens if self._tokens < need else 0.0
                    wait = (deficit / self.rate) if deficit > 0 else 0.01
                if time.time() >= deadline:
                    return False
                time.sleep(min(max(wait, 0.005), 0.25))
        finally:
            if priority:
                with self._lock:
                    self._priority_waiting -= 1

    def available(self):
        with self._lock:
            self._refill()
            return self._tokens


class QuoteBus:
    """Every open contract's live bid/ask, refreshed by one batched sweep.

    fetch_many(occ_list) -> {occ: (ask, bid, row)} is supplied by the caller
    (webull_options.ask_bid_many). If the batched shape is unavailable the
    caller's fallback loops one at a time — the bus does not care which, it
    only pays for what it is told the call cost.
    """

    def __init__(self, fetch_many, budget=None, log=None, und_price=None):
        self._fetch_many = fetch_many
        # TICK INTERPOLATION (9/2, G: "can we poll faster than 1 second?"):
        # the option door is 1/s, but the underlying streams many ticks a
        # second. Stamp every swept row with the underlying's price AT the
        # sweep so a reader can walk the quote forward with delta/gamma
        # (Webull's snapshot carries both) until the next real quote lands.
        self._und_price = und_price
        self.budget = budget or Budget()
        self._log = log or (lambda *_a, **_k: None)
        self._quotes = {}                  # occ -> (ask, bid, row, ts)
        self._watch = set()
        self._linger = {}                  # occ -> keep taping until (epoch)
        self._lock = threading.Lock()
        self._sweep_every = SWEEP_TARGET
        self._backoff_until = 0.0
        self._stop = threading.Event()
        self._thread = None
        self.sweeps = 0
        self.last_sweep_ms = 0.0
        self._tape = None                  # path of option_tape.csv (record_to)
        # BLIND-WATCH DETECTOR (9/4). On 9/4 the bus taped XLF every second
        # for forty minutes and recorded NOT ONE tick of NVDA 235C or INTC
        # 94C — the two contracts the bot actually traded that morning. It
        # was watching them and the sweep kept coming back without them, and
        # nothing anywhere said so, because a missing row is silent. Count
        # the sweeps a watched contract comes back empty and say it out loud
        # once. option_tape.csv is the only option price history that exists;
        # a hole in it is not allowed to be quiet.
        self._misses = {}                  # occ -> consecutive empty sweeps
        self._miss_told = set()

    # ---- option tape (9/2, HANDOFF-OPTION-DATA) -------------------------
    def record_to(self, path):
        """Append every swept quote to a CSV: ts,occ,bid,ask. Webull keeps
        no option tick history, so this is the only record of what our
        contracts printed. One line per contract per sweep (~1/s)."""
        self._tape = path
        try:
            import os
            if not os.path.exists(path):
                with open(path, "a", encoding="utf-8") as f:
                    f.write("ts,occ,bid,ask\n")
        except Exception:                                # noqa: BLE001
            self._tape = None

    def tape(self, occ, bid, ask, now=None):
        """Record a quote this bus did NOT fetch itself (9/4).

        The watchdog falls back to a direct ask_bid() whenever the bus has
        nothing fresh — which is exactly the case where the tape has a hole,
        because the sweep is what writes it. So the fallback writes its own
        quote here. The managed contract then has a price record no matter
        which path produced the price, which is the whole point of the tape.
        """
        if bid is None and ask is None:
            return
        self._tape_write([(str(occ), bid, ask)], now or time.time())

    def _tape_write(self, rows, now):
        if not self._tape or not rows:
            return
        try:
            with open(self._tape, "a", encoding="utf-8") as f:
                for occ, bid, ask in rows:
                    f.write("%.3f,%s,%s,%s\n" % (now, occ, bid, ask))
        except Exception:                                # noqa: BLE001
            pass

    # ---- what to watch -------------------------------------------------
    def watch(self, occ):
        if not occ:
            return
        with self._lock:
            self._watch.add(str(occ))
            self._linger.pop(str(occ), None)   # back in the trade: no longer just lingering

    # AFTER-EXIT LINGER (9/9, G: "analyze every single trade after exiting").
    # The tape used to stop the second a position closed, so the one question
    # a post-mortem must answer — was that stop a clip or a save? — had no
    # data: META 655C's 4.30 bounce 30 s after its 3.80 stop-out was on tape
    # by luck alone. Now an exited contract keeps being quoted for LINGER_S
    # more seconds. Same sweep, same one call per second — a lingering
    # contract only costs a slot in the 20-symbol batch.
    LINGER_S = 600.0

    def unwatch(self, occ, linger=None):
        occ = str(occ)
        keep = self.LINGER_S if linger is None else float(linger or 0)
        with self._lock:
            if keep > 0 and occ in self._watch:
                self._linger[occ] = time.time() + keep
                return
            self._linger.pop(occ, None)
            self._watch.discard(occ)
            self._quotes.pop(occ, None)

    def _expire_lingers(self):
        """Drop contracts whose after-exit window is over. Lock held by caller."""
        now = time.time()
        for o, until in list(self._linger.items()):
            if now >= until:
                self._linger.pop(o, None)
                self._watch.discard(o)
                self._quotes.pop(o, None)

    def watching(self):
        with self._lock:
            return sorted(self._watch)

    # ---- reading -------------------------------------------------------
    def get(self, occ, max_age=STALE_AFTER):
        """(ask, bid, row) or (None, None, None) if there is no fresh quote.

        A stale quote is never returned as if it were live — the watchdog
        must not sell off a price from thirty seconds ago.
        """
        with self._lock:
            q = self._quotes.get(str(occ))
        if not q:
            return (None, None, None)
        ask, bid, row, ts = q
        if max_age and (time.time() - ts) > max_age:
            return (None, None, None)
        return (ask, bid, row)

    def age(self, occ):
        with self._lock:
            q = self._quotes.get(str(occ))
        return None if not q else (time.time() - q[3])

    # ---- the sweeper ---------------------------------------------------
    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="quote-bus")
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _run(self):
        while not self._stop.is_set():
            started = time.time()
            try:
                self._sweep_once()
            except Exception as e:                       # noqa: BLE001
                # A sweep that dies must never take the bus down with it —
                # the resting stops at Webull are still guarding everything.
                self._log("quote-bus sweep error: %s" % str(e)[:120])
            took = time.time() - started
            self.last_sweep_ms = took * 1000.0
            _eff = max(self._sweep_every,
                       getattr(self, "_chunk_floor", SWEEP_TARGET))
            # SLOW-SWEEP TELL (9/2): if one batched call is eating more than
            # the whole sweep budget, say so once a minute with the number —
            # that's the difference between "bus is slow" and "Webull is slow".
            if took > self._sweep_every * 1.4 and time.time() - getattr(self, "_slow_said", 0) > 60:
                self._slow_said = time.time()
                self._log("quote sweep took %.2fs (target %.2fs, %d contracts) — Webull HTTP latency, not the bus"
                          % (took, self._sweep_every, len(self._watch)))
            gap = _eff - took
            if gap > 0:
                self._stop.wait(gap)

    def _sweep_once(self):
        with self._lock:
            self._expire_lingers()
            occs = sorted(self._watch)
        if not occs:
            # Nothing open. Idle cheaply and give the whole budget back.
            self._stop.wait(0.5)
            return
        # CHUNK-AWARE (12/6 audit M8): the snapshot door takes 20 symbols
        # per call at 1 call/sec. A 45-contract book is THREE calls, so the
        # sweep interval floor is ceil(n/20)*1.05s — a flat 1.05s sweep of
        # 45 contracts fired 171 snapshot calls/min into a 60/min door.
        # One budget token per CHUNK, prepaid here and honored by the
        # fetcher's own pacing (no double-count).
        import math as _math
        _chunks = max(1, int(_math.ceil(len(occs) / 20.0)))
        # The floor is per-chunk door time. min() with _sweep_every:
        # production never runs below SWEEP_TARGET (429 backoff only
        # raises it), so this is chunks*SWEEP_TARGET there — but a
        # deliberately faster _sweep_every (the blind-sweep test runs
        # 0.05s) must not be overridden back to 1.05s, or 30 misses
        # take 31s and the BLIND tell never fires inside the test.
        self._chunk_floor = _chunks * min(SWEEP_TARGET, self._sweep_every)
        if not self.budget.take(_chunks, priority=False, timeout=5.0,
                                reserve=ORDER_RESERVE):
            return                                       # budget starved
        _owner = getattr(self._fetch_many, "__self__", None)
        if _owner is not None:
            try:
                _owner._bus_prepaid = _chunks
            except Exception:                             # noqa: BLE001
                pass
        try:
            got = self._fetch_many(occs) or {}
        except Exception as e:                           # noqa: BLE001
            if _owner is not None:
                try:
                    _owner._bus_prepaid = 0
                except Exception:                         # noqa: BLE001
                    pass
            if "429" in str(e) or "TOO_MANY" in str(e).upper():
                self._on_429()
            else:
                self._log("quote sweep failed: %s" % str(e)[:120])
            return
        now = time.time()
        tape_rows = []
        with self._lock:
            for occ, val in got.items():
                try:
                    ask, bid, row = val
                except Exception:                        # noqa: BLE001
                    continue
                if self._und_price is not None and isinstance(row, dict):
                    try:
                        _u = "".join(ch for ch in str(occ) if ch.isalpha())
                        _u = _u[:-1] if _u[-1:] in ("C", "P") else _u
                        _s = self._und_price(_u)
                        if _s:
                            row["_und_at_sweep"] = float(_s)
                            row["_und_sym"] = _u
                    except Exception:                    # noqa: BLE001
                        pass
                self._quotes[str(occ)] = (ask, bid, row, now)
                tape_rows.append((str(occ), bid, ask))
        self.sweeps += 1
        self._tape_write(tape_rows, now)
        # BLIND-WATCH DETECTOR (9/4) — see __init__. Anything we ASKED for
        # and did not get back is counted; at 30 straight misses (~30s) it
        # says so once, by name. Getting it back resets the count, so a
        # single dropped sweep never cries wolf.
        try:
            _got = set(str(k) for k in got)
            for _o in occs:
                if _o in _got:
                    self._misses.pop(_o, None)
                    self._miss_told.discard(_o)
                    continue
                n = self._misses.get(_o, 0) + 1
                self._misses[_o] = n
                if n >= 30 and _o not in self._miss_told:
                    self._miss_told.add(_o)
                    self._log("QUOTE BUS BLIND on %s — asked for it in %d "
                              "straight sweeps and Webull returned no row. "
                              "Nothing is being taped for that contract; the "
                              "watchdog is running on direct quotes." % (_o, n))
        except Exception:                                # noqa: BLE001
            pass
        self._recover()

    def _on_429(self):
        self.budget.rejections += 1
        self._backoff_until = time.time() + BACKOFF_SECONDS
        self._sweep_every = min(SWEEP_CEILING, self._sweep_every * 2.0)
        self._log("rate limited — quote sweeps slowed to %.2fs for %ds"
                  % (self._sweep_every, int(BACKOFF_SECONDS)))

    def _recover(self):
        if time.time() < self._backoff_until:
            return
        _floor = getattr(self, "_chunk_floor", SWEEP_TARGET)
        if self._sweep_every > _floor:
            self._sweep_every = max(_floor, self._sweep_every * 0.8)

    # ---- for the popup -------------------------------------------------
    def status(self):
        return {
            "watching": len(self._watch),
            "sweep_every_s": round(self._sweep_every, 3),
            "last_sweep_ms": round(self.last_sweep_ms, 1),
            "sweeps": self.sweeps,
            "budget_left": round(self.budget.available(), 1),
            "budget_takes": getattr(self.budget, "takes", 0),
            "budget_callers": getattr(self.budget, "callers", {}),
            "rate_limited": self.budget.rejections,
        }
