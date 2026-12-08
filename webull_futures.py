"""
webull_futures.py — real futures orders, behind the switch and behind honesty.

This file only ever runs when ALL of these are true: live mode is on, the
futures switch in settings.json is on, and a futures call came in. Until his
Webull futures data subscription exists none of it can be exercised for real,
so it is built the same way order_status and cancel were built in
webull_options.py: the SDK's endpoint names for futures are not stable or
documented well, so every call PROBES a list of plausible names and shapes,
uses the first one that answers, and refuses loudly — nothing sent, position
untouched — when none do. A refused order is a message; a guessed one is a
margin position you didn't mean to have.

Deliberate choices, written down so they're not rediscovered the hard way:

  - Quantity is ONE contract, always, whatever the book or the browser says.
    NQ is $20 a point; the first live futures trades should be too small to
    hurt while the plumbing proves itself. Raising this is a one-line change
    that should be made on purpose, after supervised fills.
  - The front-month contract is resolved from the SDK's instrument list and
    nearest expiry. If that can't be worked out with certainty, refuse —
    trading the wrong month is a real position in the wrong thing.
  - Every live entry carries a broker-side protective stop (12/7 wiring):
    the entry goes out under a client order id reserved before the send,
    the fill is re-read from the broker by that exact id, and only then is
    a GTC STOP_LOSS submitted and verified by re-read (positions.Book
    .arm_futures_stop drives it). Webull has no OCO for futures, so the
    stop is a separate order placed AFTER the fill; if it cannot be
    verified, futures entries HALT (Book.futures_halt) and nothing else is
    sent — a position is never silently left unprotected. Exits go
    THROUGH that stop (replace to MARKET), never beside it.
"""

import hashlib
import json
import os
from datetime import datetime

import positions


class FuturesRefused(Exception):
    """Nothing was sent, and here's why, in English."""


def _try(wb, holders, verbs, *args, **kw):
    """Probe the SDK through the connection webull_options already made.
    Returns (body, why_it_failed). Mirrors WebullOptions._try_calls."""
    try:
        return wb._try_calls(holders, verbs, *args, **kw)   # noqa: SLF001
    except Exception as e:                                  # noqa: BLE001
        return None, str(e)


# CME month codes and the quarterly cycle the index futures roll on (Mar, Jun,
# Sep, Dec = H, M, U, Z). Used both to read the SDK's contract codes and to
# compute a front month when the SDK says nothing.
_MONTH_CODE = {1: "F", 2: "G", 3: "H", 4: "J", 5: "K", 6: "M",
               7: "N", 8: "Q", 9: "U", 10: "V", 11: "X", 12: "Z"}
_QUARTERLY = {3, 6, 9, 12}
# The index futures the rooms actually call. These roll on the quarterly cycle,
# so a code can be computed for them safely. Anything else (CL, GC, …) has its
# own cycle and is left to the SDK — guessing there could pick the wrong month.
_INDEX_ROOTS = {"NQ", "MNQ", "NNQ", "ES", "MES", "NES", "RTY", "M2K", "YM", "MYM"}

# THE PAIR THIS PATH TRADES, and the only two numbers about them that
# matter here: the tick they price on and what one point pays. ONE place —
# protective_stop_order() rounds the stop to this tick, the gate below is keyed
# on these symbols, and futures_protection_proof.py prints its dollar risk from
# them instead of carrying its own copy. bridge.FUT_MULT holds the same
# per-point value for every futures product the bridge knows; these rows
# must agree with it, and test_futures_protection.py pins them together so a
# change to either side fails a test instead of mispricing a trade.
#
# NANOS ONLY (Gian, 2026-12-07): the traded pair is NES/NNQ — CME E-nanos,
# one tenth the micro. NES: $0.50/pt, 0.5-pt tick ($0.25). NNQ: $0.20/pt,
# 0.5-pt tick ($0.10). MES/MNQ rows stay as specs (positions pricing, tests)
# but FUT_TRADED is what the gate summary and the proof run judge.
FUT_SPECS = {"NES": {"tick": 0.5, "point_value": 0.5},
             "NNQ": {"tick": 0.5, "point_value": 0.2},
             "MES": {"tick": 0.25, "point_value": 5.0},
             "MNQ": {"tick": 0.25, "point_value": 2.0}}
FUT_TRADED = ("NES", "NNQ")


def proof_symbol(symbol):
    """The traded contract whose proof governs this call, or None.

    NANOS ONLY, ALWAYS (Gian, 2026-12-07): the bridge rewrites a room's
    ES/NQ (and any MES/MNQ) to NES/NNQ before this module sees it. The same
    mapping is derived here so a call that reaches the gate by any other
    road is still measured against the contract it would actually buy.
    Anything else (MGC, MCL, MYM…) answers None: the stop loop has never
    been proven for it.
    """
    s = str(symbol or "").upper()
    if s in FUT_SPECS:
        return s
    return {"ES": "NES", "NQ": "NNQ"}.get(s)


def _fut_rows(wb, root):
    """Pull this root's contract list from the SDK. The futures-instrument call
    lives on the DATA client (market data), not the trade client, and it wants
    category=US_FUTURES plus a code/symbols — the old code passed a bare symbol
    to the trade client, which is why it came back with nothing. Probe both
    clients, every plausible method name, every plausible arg shape."""
    objs = []
    for attr in ("_data", "trade", "_api"):
        o = getattr(wb, attr, None)
        if o is not None:
            objs.append(o)
    objs.append(wb)
    holders = []
    for o in objs:
        holders.append(o)
        for a in dir(o):
            if a.startswith("_"):
                continue
            low = a.lower()
            if "futur" in low or "instrument" in low or "market" in low:
                try:
                    holders.append(getattr(o, a))
                except Exception:                       # noqa: BLE001
                    pass
    shapes = [((), {"category": "US_FUTURES", "code": root}),
              ((), {"category": "US_FUTURES", "symbols": root}),
              (("US_FUTURES",), {"code": root}),
              (("US_FUTURES", root), {}),
              ((root,), {})]
    for h in holders:
        for m in dir(h):
            low = m.lower()
            if m.startswith("_") or "futur" not in low or "instrument" not in low:
                continue
            fn = getattr(h, m, None)
            if not callable(fn):
                continue
            for args, kw in shapes:
                try:
                    res = fn(*args, **kw)
                except TypeError:
                    continue
                except Exception:                       # noqa: BLE001
                    continue
                body = res.json() if hasattr(res, "json") else res
                rows = body.get("data") if isinstance(body, dict) else body
                if rows:
                    return rows
    return []


def _computed_front(root):
    """The standard quarterly front-month code for an index root, from today's
    date. As of Aug 2026 MNQ -> MNQU6 (Sep). Only used as a fallback when the
    SDK won't answer, and only for the quarterly index roots — so a real call
    goes out instead of being missed for a data hiccup."""
    if root not in _INDEX_ROOTS:
        return None
    now = datetime.utcnow()
    for add in range(0, 13):
        m = (now.month - 1 + add) % 12 + 1
        yy = now.year + (now.month - 1 + add) // 12
        if m in _QUARTERLY:
            # If we're already past this quarter's expiry (~3rd Friday, day 18),
            # it's rolling — skip to the next quarter.
            if add == 0 and now.day > 18:
                continue
            return "%s%s%d" % (root, _MONTH_CODE[m], yy % 10)
    return None


def front_month(wb, symbol):
    """The contract code actually trading right now for this root — MNQ means
    MNQU6 or MNQZ6 depending on the week. Nearest tradable expiry in the future
    wins; if the SDK won't say, the quarterly code is computed for index roots so
    the trade still goes out."""
    root = str(symbol).upper()
    rows = _fut_rows(wb, root)
    best = None
    today = datetime.utcnow().strftime("%Y-%m-%d")
    for r in rows:
        if not isinstance(r, dict):
            continue
        # Tradable only: OC = open/tradable, CO = liquidate-only, NT = no-trade.
        if str(r.get("status", "OC")).upper() not in ("OC", ""):
            continue
        code = (r.get("symbol") or r.get("contract_code") or
                r.get("instrument_id") or "")
        if not code:
            continue
        rc = str(r.get("code", "")).upper()
        if rc and rc != root and not str(code).upper().startswith(root):
            continue
        exp = str(r.get("last_trading_date") or r.get("settlement_date") or
                  r.get("expire_date") or r.get("expiration_date") or
                  r.get("last_trade_date") or "")
        if exp and exp < today:
            continue
        if best is None or (exp and exp < best[1]):
            best = (code, exp or "9999-99-99")
    if best:
        return best[0]
    comp = _computed_front(root)
    if comp:
        return comp
    raise FuturesRefused(
        "couldn't work out which %s contract is front month (SDK gave nothing "
        "usable and it's not a quarterly index root I can compute). No order "
        "was sent — trading the wrong month is a real position in the wrong "
        "thing." % symbol)


def _order_id_of(body):
    if not isinstance(body, dict):
        return None
    data = body.get("data")
    if isinstance(data, dict):
        got = data.get("order_id") or data.get("orderId")
        if got:
            return got
    return body.get("order_id") or body.get("orderId") or body.get("client_order_id")


# Business answers: Webull UNDERSTOOD the order and rejected it for a real-
# world reason — money, permissions. Probing other endpoint shapes after one
# of these is pure noise (same account, same money, same no), and it buried
# the one line that mattered on 8/11 under two fallback errors. Translate to
# plain English and stop immediately.
_BUSINESS = (
    ("BUYING_POWER", "your Webull FUTURES account doesn't have enough money "
     "in it for one {contract}. The order itself was fine - Webull checked "
     "it and only rejected the funds. Move money into the Futures account "
     "(Webull app: Transfer Money -> to your Futures account), and the next "
     "call fires."),
    ("ACCOUNT_NOT_SUPPORT", "Webull says this account can't take futures "
     "orders - the futures account may still be pending approval. Check "
     "Account Management in the Webull app."),
    ("NON_FUTURES_ACCOUNT", "the order was routed at a non-futures account - "
     "check execution.webull.futures_account_id."),
    ("TRADE_NOT_ALLOWED", "Webull refused: futures trading not allowed on "
     "this contract or account right now."),
)


def _business_stop(text, contract):
    """Raise the plain-English refusal if this error is a business answer."""
    up = str(text).upper()
    if "417" not in up and "OAUTH_OPENAPI" not in up:
        return
    for key, msg in _BUSINESS:
        if key in up:
            raise FuturesRefused(msg.format(contract=contract))


def _place(wb, contract, side, qty, limit=None, client_order_id=None):
    """Send one futures order. The old code passed a bare dict as the only
    argument and every endpoint 'answered' with a TypeError — 'no endpoint
    answered'. The options path proves the SDK wants place_order(account_id,
    [order]); futures share it. So build a proper order and try that signature
    first, then probe broadly across the trade client's order holders and the
    other plausible arg shapes. Still refuses cleanly if nothing takes it — a
    futures order is never sent blind."""
    import uuid
    fut_acct = getattr(wb, "futures_account_id", None)
    if not fut_acct:
        # Never fall back to the options account - Webull rejects a futures
        # order there (NON_FUTURES_ACCOUNT), the exact loop we are fixing.
        raise FuturesRefused(
            "no Webull FUTURES account is set, so nothing was sent. Set "
            "execution.webull.futures_account_id to your futures account "
            "number so MNQ/MES route there instead of your options account.")
    # The client order id is the ONLY durable handle on this order: it is what
    # get_order_detail is asked about afterwards. A caller that must reconcile
    # the fill (futures_protection_proof.py) reserves its own id BEFORE the
    # send, so an ambiguous response can still be looked up. Everything else
    # keeps the random one.
    cid = str(client_order_id) if client_order_id else uuid.uuid4().hex[:32]
    otype = "LIMIT" if limit else "MARKET"

    # Two order shapes, tried in order. The FIRST mirrors the OPTIONS order this
    # SDK already accepts every day — a combo/legs envelope sent through
    # order_v3.place_order(account_id, [order]). If futures ride the same
    # endpoint (they share the trade client), this is the one that takes. The
    # SECOND is the flat place_order_v2 dict, kept as a fallback.
    leg = {"side": side, "quantity": str(int(qty)), "symbol": contract,
           "instrument_type": "FUTURES", "market": "US"}
    combo = {"client_order_id": cid, "combo_type": "NORMAL",
             "order_type": otype, "quantity": str(int(qty)), "side": side,
             "time_in_force": "DAY", "entrust_type": "QTY",
             "instrument_type": "FUTURES", "market": "US", "symbol": contract,
             "legs": [leg]}
    flat = {"client_order_id": cid, "symbol": contract,
            "instrument_type": "FUTURES", "market": "US", "side": side,
            "quantity": str(int(qty)), "qty": str(int(qty)),
            "order_type": otype, "time_in_force": "DAY", "entrust_type": "QTY"}
    if fut_acct:
        flat["account_id"] = flat["accountId"] = str(fut_acct)
        combo["account_id"] = str(fut_acct)
    if limit:
        px = "%.2f" % float(limit)
        for d in (combo, leg, flat):
            d["limit_price"] = px
        flat["price"] = px

    # Prefer the exact method+signature options uses, then broaden. Each attempt
    # captures Webull's REAL response body on rejection (not just the status) so
    # a supervised first trade tells us precisely which field it dislikes.
    tr = getattr(wb, "trade", None)
    errors = []

    def _run(fn, mname, *args):
        try:
            res = fn(*args)
        except TypeError:
            return None                                 # wrong signature, skip
        except Exception as e:                          # noqa: BLE001
            _business_stop(e, contract)     # a real answer ends the probing
            errors.append("%s: %s" % (mname, str(e)[:110]))
            return None
        code = getattr(res, "status_code", 200)
        try:
            body = res.json() if hasattr(res, "json") else res
        except Exception:                               # noqa: BLE001
            body = {}
        if code != 200:
            # The body is where Webull says WHY — keep it, that's the whole point.
            _business_stop(body, contract)  # a real answer ends the probing
            errors.append("%s: HTTP %s %s" % (mname, code, str(body)[:150]))
            return None
        oid = _order_id_of(body)
        # A 200 with an error message inside is still a rejection.
        if not oid and isinstance(body, dict) and (body.get("code") or body.get("msg")):
            errors.append("%s: %s" % (mname, str(body)[:150]))
            return None
        return oid or "unknown"

    # 1) The proven options path first: order_v3.place_order(account, [combo]).
    ov3 = getattr(tr, "order_v3", None) if tr is not None else None
    if ov3 is not None and hasattr(ov3, "place_order"):
        got = _run(ov3.place_order, "order_v3.place_order", fut_acct, [combo])
        if got:
            return got

    # 2) Broad probe: every place/submit/create-order method, options-style
    # (account, [combo]) first, then the flat place_order_v2 dict shapes.
    holders = []
    if tr is not None:
        holders.append(("trade", tr))
        for a in dir(tr):
            if a.startswith("_"):
                continue
            low = a.lower()
            if "order" in low or "futur" in low or "trade" in low:
                try:
                    holders.append((a, getattr(tr, a)))
                except Exception:                       # noqa: BLE001
                    pass
    shapes = [(fut_acct, [combo]), (fut_acct, combo), (fut_acct, flat),
              ([combo],), (combo,), (flat,)] if fut_acct else \
             [([combo],), (combo,), (flat,)]
    for hname, h in holders:
        for m in dir(h):
            low = m.lower()
            if m.startswith("_"):
                continue
            if not ((("place" in low or "submit" in low or "create" in low)
                     and "order" in low) or ("futur" in low and "order" in low)):
                continue
            fn = getattr(h, m, None)
            if not callable(fn):
                continue
            use = shapes
            if "v2" in low:
                # place_order_v2 wants a flat dict; a [combo] list crashes it
                # inside the SDK ('list' object has no attribute 'items').
                use = [a for a in shapes
                       if not any(isinstance(x, list) for x in a)]
            for args in use:
                got = _run(fn, "%s.%s" % (hname, m), *args)
                if got:
                    return got
    raise FuturesRefused(
        "Webull wouldn't take the futures order the ways I know how to send one "
        "(%s). Nothing went out — the first live futures trade is a supervised "
        "one; send me the bridge log line." % (" | ".join(errors[:3]) or
                                               "no endpoint answered"))


# Index futures trade on a clean 25-point grid, so snap the entry there: an
# alert "Short NQ @ 29723" becomes 29725. ONLY the index symbols - snapping oil
# (70) or gas (3.4) to 25 would send a wildly wrong price, so those pass through.
FUT_ROUND25 = {"NQ", "MNQ", "NNQ", "ES", "MES", "NES", "YM", "MYM", "RTY", "M2K"}


# His rule, 8/12, confirmed: snap the entry to the next 25 IN YOUR FAVOUR, not
# to the nearest one. A short sells at the round number above (29,833 -> 29,850,
# a better price than the 29,825 "nearest" used to give); a long buys at the
# round number below (29,833 -> 29,825). Index futures respect these levels, so
# the fill sits where the market actually turns instead of mid-air.
def _round_entry(sym, px, direction=None):
    try:
        v = float(px)
    except (TypeError, ValueError):
        return px
    if str(sym).upper() not in FUT_ROUND25:
        return v            # oil at 70 or gold at 4475 has no 25-pt grid
    import math
    short = str(direction or "").upper().startswith("S")
    if short:
        return math.ceil(v / 25.0) * 25.0      # sell higher
    return math.floor(v / 25.0) * 25.0         # buy lower


# When the room posts no stop or target of his own, these are the defaults he
# wants on every futures trade: 10 points of risk, 25 points of reward
# (2.5:1) — his adopted MES step-scaling plan (2026-12-06; fallback pick
# confirmed 2026-12-07, replacing the old 25/50).
FUT_STOP_PTS = 7.0
FUT_TARGET_PTS = 25.0


def _entry_clears_stop(direction, entry, stop):
    """Is this bracket a trade at all, or an instant scratch? (9/10)

    Found by the Chika replay, not by a test: she called "starter long 220s,
    stop 200", and the round-number rule — which moves a long's entry DOWN to
    the next 25 — put the entry at exactly 29,200. Her stop. An order whose
    entry IS its stop is not a trade; it is a fill and an immediate stop-out,
    for a commission and a slippage.

    The round-number wait and a caller's stop are each sane alone. Together
    they can collide, and nothing downstream would have noticed: both prices
    are real, the bracket is well-formed, and the broker would take it.
    """
    try:
        e, s = float(entry), float(stop)
    except (TypeError, ValueError):
        return True                     # unknown -> do not block on a guess
    if str(direction or "").upper().startswith("S"):
        return s > e                    # a short's stop must sit ABOVE it
    return s < e                        # a long's stop must sit BELOW it


def _bracket(direction, entry, their_stop=None, their_target=None):
    """(planned stop, planned target) for a futures entry.

    THEIRS WINS when posted — his call: "theirs first, mine as fallback". The
    fixed 25/50 only fills the missing numbers. These values are not broker
    orders. Direction decides which side each level sits on."""
    try:
        e = float(entry)
    except (TypeError, ValueError):
        return their_stop, their_target
    short = str(direction or "").upper().startswith("S")
    stop = their_stop
    if stop is None:
        stop = e + FUT_STOP_PTS if short else e - FUT_STOP_PTS
    target = their_target
    if target is None:
        target = e - FUT_TARGET_PTS if short else e + FUT_TARGET_PTS
    return stop, target


def protective_stop_order(contract, direction, qty, fill, stop, client_order_id):
    """A *standalone* broker stop for an exact filled futures contract.

    Webull supports STOP_LOSS/GTC for futures but no linked OCO/OTOCO. Never
    submit a simultaneous target order: after one exit fills, the other can
    reverse the position. This payload is not sent until the fill, exact
    contract, side and remaining quantity have all been broker-confirmed.
    """
    import math
    import re
    contract = str(contract or '').upper()
    direction = str(direction or '').upper()
    _roots = '|'.join(sorted(FUT_SPECS))
    if not re.fullmatch(r'(?:%s)[FGHJKMNQUVXZ]\d{1,2}' % _roots, contract):
        raise FuturesRefused('protective stop needs the exact filled %s contract'
                             % _roots.replace('|', '/'))
    if direction not in ('LONG', 'SHORT') or int(qty) != 1:
        raise FuturesRefused('protective stop needs an exact one-lot direction and size')
    if not re.fullmatch(r'[A-Za-z0-9]{1,32}', str(client_order_id or '')):
        raise FuturesRefused('protective stop needs a durable client order ID')
    try:
        fill, stop = float(fill), float(stop)
    except (TypeError, ValueError):
        raise FuturesRefused('protective stop needs confirmed fill and stop prices') from None
    if not (math.isfinite(fill) and math.isfinite(stop) and fill > 0 and stop > 0):
        raise FuturesRefused('protective stop prices must be finite and positive')
    if (direction == 'LONG' and stop >= fill) or (direction == 'SHORT' and stop <= fill):
        raise FuturesRefused('protective stop is on the wrong side of the fill')
    _tick = FUT_SPECS[contract[:3]]['tick']
    if abs(stop / _tick - round(stop / _tick)) > 1e-8:
        raise FuturesRefused('%s stop must be on a %g-point tick'
                             % (contract[:3], _tick))
    return {'combo_type': 'NORMAL', 'client_order_id': str(client_order_id),
            'symbol': contract, 'instrument_type': 'FUTURES', 'market': 'US',
            'order_type': 'STOP_LOSS', 'stop_price': f'{stop:.2f}'.rstrip('0').rstrip('.'),
            'quantity': '1', 'side': 'SELL' if direction == 'LONG' else 'BUY',
            'time_in_force': 'GTC', 'entrust_type': 'QTY'}


def _stop_api(wb):
    account = getattr(wb, 'futures_account_id', None)
    api = getattr(getattr(wb, 'trade', None), 'order_v3', None)
    if not account or api is None or not all(hasattr(api, n) for n in
                                               ('place_order', 'get_order_detail',
                                                'cancel_order')):
        raise FuturesRefused('exact Webull futures stop API unavailable')
    return account, api


def _new_client_id(prefix):
    """A durable client order id, reserved BEFORE the send (<=32 alnum).

    The client id is the only handle on an order whose response was
    ambiguous, so the live path reserves entry and stop ids up front and
    writes them on the book record before anything is submitted — the same
    discipline futures_protection_proof.py proved with.
    """
    return "%s%s%s" % (prefix, datetime.utcnow().strftime("%y%m%d%H%M%S"),
                       os.urandom(2).hex())


def _detail_row(api, account, cid):
    """This exact order as the broker describes it, or None. Never a list
    scan: an order is looked up by the id reserved for it."""
    try:
        detail = api.get_order_detail(account, cid)
        if getattr(detail, "status_code", None) != 200:
            return None
        data = detail.json()
    except Exception:                                       # noqa: BLE001
        return None
    rows = data.get("orders") if isinstance(data, dict) else None
    if isinstance(rows, list) and rows:
        # A just-placed order's detail can briefly carry more than one
        # row; the exact order is the one whose client id matches —
        # never guess from position in the list.
        for r in rows:
            if isinstance(r, dict) and str(r.get("client_order_id")) == str(cid):
                return r
        return rows[0] if len(rows) == 1 and isinstance(rows[0], dict) else None
    row = data
    return row if isinstance(row, dict) else None


def _row_num(row, *names):
    for n in names:
        v = row.get(n)
        if v not in (None, "", "0", 0):
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
    return None


_ENTRY_DEAD = ("CANCEL", "REJECT", "FAIL", "EXPIR")


def confirmed_entry_fill(wb, entry_cid, contract, side, wait_s=20.0,
                         poll_s=2.5):
    """The broker-confirmed fill price for THIS entry order, or a refusal.

    The protective stop may only be built on a fill the broker itself
    reported: exact client id, exact contract, exact side, one contract,
    a real average price. Anything else — a mismatch, a dead order, a read
    that never settles — raises FuturesRefused and the caller halts. A stop
    computed off an assumed fill can sit on the wrong side of the real one.
    Polls briefly because a just-filled order can take seconds to report;
    the deadline is short because the fill watcher already saw FILLED.
    """
    import time
    account, api = _stop_api(wb)
    contract = str(contract or "").upper()
    side = str(side or "").upper()
    end = time.time() + float(wait_s)
    last = "unknown"
    while True:
        row = _detail_row(api, account, entry_cid)
        if row is not None:
            last = str(row.get("status") or "").upper() or "unknown"
            if str(row.get("client_order_id") or "") != str(entry_cid) \
                    or str(row.get("symbol") or "").upper() != contract \
                    or str(row.get("side") or "").upper() != side:
                raise FuturesRefused(
                    "entry %s reads back as %s %s, not %s %s — the fill "
                    "cannot be proven, so no stop was placed"
                    % (entry_cid, row.get("side"), row.get("symbol"),
                       side, contract))
            if "FILL" in last and "PART" not in last:
                qty = _row_num(row, "filled_quantity", "filledQuantity",
                               "quantity", "total_quantity")
                px = _row_num(row, "avg_fill_price", "avgFillPrice",
                              "filled_avg_price", "average_price",
                              "avg_price", "filled_price", "price")
                if qty is not None and int(qty) != 1:
                    raise FuturesRefused(
                        "entry %s filled %g contracts, not 1 — no stop "
                        "was placed on an unproven size" % (entry_cid, qty))
                if not px:
                    raise FuturesRefused(
                        "entry %s is FILLED but the broker gave no fill "
                        "price — no stop was placed" % entry_cid)
                return float(px)
            if any(k in last for k in _ENTRY_DEAD):
                raise FuturesRefused(
                    "entry %s is %s at the broker — the book and the "
                    "broker disagree about this fill" % (entry_cid, last))
        if time.time() >= end:
            raise FuturesRefused(
                "entry %s never read back FILLED (last status: %s) — "
                "no stop was placed on an unconfirmed fill"
                % (entry_cid, last))
        time.sleep(float(poll_s))


def _same_price(a, b):
    """Numeric price equality across string formats ('7234.50' == '7234.5').

    Proven live 2026-12-08: the broker echoes stop prices with trailing
    zeros the payload strips, so a string compare refused a working stop
    at a half-point price. Prices are tick-aligned (0.5 here), so exact
    float equality after parsing is safe at these magnitudes; anything
    unparseable is not the same price.
    """
    try:
        return float(a) == float(b)
    except (TypeError, ValueError):
        return False


def protective_stop_status(wb, payload, allow_market=False):
    """The exact order's broker status, or a refusal; never guess from a list."""
    return protective_stop_detail(wb, payload, allow_market=allow_market)[0]


def protective_stop_detail(wb, payload, allow_market=False):
    """(status, avg_fill_price) for this exact stop order, or a refusal.

    Same exact-match validation as protective_stop_status — the price is
    only ever read off a row that already proved it IS this order.
    """
    account, api = _stop_api(wb)
    cid = payload['client_order_id']
    try:
        import time
        # A just-placed order's detail can lag or flake a beat behind the
        # place response (observed live 2026-12-08: the submit check
        # passed and the immediate re-read refused the same working
        # stop). Retry the READ+match only — never the submit — with
        # spacing that respects the Order Detail rate limit.
        last_exc = None
        for attempt in range(9):
            if attempt:
                time.sleep(3.0)
            try:
                row = _detail_row(api, account, cid)
                if row is None:
                    raise ValueError('detail unavailable')
                otype = str(row.get('order_type') or '')
                # The live detail row names the size total_quantity
                # (proven against the real broker 2026-12-08: a working
                # stop read back with no 'quantity' key at all, and this
                # match refused a stop that was in fact working). Accept
                # either key; the value must still be exactly the
                # payload's one lot.
                qty = row.get('quantity')
                if qty is None:
                    qty = row.get('total_quantity')
                if (str(row.get('client_order_id')) != cid
                        or str(row.get('symbol')) != payload['symbol']
                        or str(row.get('side')) != payload['side']
                        or otype not in (('STOP_LOSS', 'MARKET') if allow_market else ('STOP_LOSS',))
                        or (otype == 'STOP_LOSS'
                            and not _same_price(row.get('stop_price'),
                                                payload['stop_price']))
                        or str(qty) != payload['quantity']):
                    raise ValueError(
                        'detail does not match the protective stop '
                        '(cid=%r symbol=%r side=%r type=%r stop=%r qty=%r)'
                        % (row.get('client_order_id'), row.get('symbol'),
                           row.get('side'), otype, row.get('stop_price'),
                           qty))
                status = str(row.get('status') or '').upper()
                px = _row_num(row, "avg_fill_price", "avgFillPrice",
                              "filled_avg_price", "average_price", "avg_price",
                              "filled_price", "price")
                return status, px
            except ValueError as exc:
                last_exc = exc
        raise last_exc
    except FuturesRefused:
        raise
    except Exception as exc:
        raise FuturesRefused('protective stop unverified; inspect exact client ID at broker') from exc


def submit_protective_stop(wb, payload):
    """Submit once, then prove broker holds this exact working STOP_LOSS.

    Never probe alternate submit methods after an ambiguous response: the
    first request may already have created a working stop. The client ID is
    caller-supplied and must be durably reserved before invoking this method.
    Live callers: futures_protection_proof.py (the supervised one-lot run
    that writes the proof the entry gate reads) and positions.Book
    .arm_futures_stop (the live entry path, on a broker-confirmed fill).
    """
    account, api = _stop_api(wb)
    try:
        api.place_order(account, [payload])
    except Exception as exc:
        raise FuturesRefused('protective stop submission uncertain; check exact client ID at broker') from exc
    if protective_stop_status(wb, payload) not in ('PENDING', 'SUBMITTED'):
        raise FuturesRefused('protective stop is not working at broker')
    return payload['client_order_id']


def cancel_protective_stop(wb, payload):
    """An exit may proceed only after CANCELLED is confirmed; FILLED means flat.

    Any uncertain status means do not send a separate close that could reverse
    a one-lot position. The broker status, not a successful HTTP cancel, wins.
    """
    account, api = _stop_api(wb)
    cid = payload['client_order_id']
    try:
        api.cancel_order(account, cid)
    except Exception:
        pass                         # a fill may have raced the cancel
    status = protective_stop_status(wb, payload)
    if status == 'CANCELLED':
        return 'cancelled'
    if status == 'FILLED':
        return 'filled'
    raise FuturesRefused('protective stop still working or uncertain; no separate close sent')


def request_exit_through_stop(wb, payload):
    """Convert this one protective stop to MARKET; never send a second exit.

    Webull documents modifying a futures STOP_LOSS order to MARKET. If the
    stop filled concurrently, detail will say FILLED; if status is uncertain,
    leave the position unresolved and do not issue another order.
    """
    account, api = _stop_api(wb)
    status = protective_stop_status(wb, payload, allow_market=True)
    if status == 'FILLED':
        return 'filled'
    if status not in ('PENDING', 'SUBMITTED'):
        raise FuturesRefused('protective stop status uncertain; no separate exit sent')
    try:
        api.replace_order(account, [{
            'client_order_id': payload['client_order_id'],
            'order_type': 'MARKET', 'quantity': payload['quantity']}])
    except Exception as exc:
        raise FuturesRefused('stop-to-market replacement uncertain; inspect exact order') from exc
    # A successful replace response is not a confirmed fill. The caller must
    # reconcile this exact order's execution before marking the trade closed.
    return 'replace_requested'


def move_protective_stop(wb, payload, new_stop):
    """Move a working stop to a new price in place (same client id).

    Used when the room loosens their stop past the resting broker stop —
    leaving the old, tighter stop in place would exit the trade before the
    room's level. The replace is verified by re-read. Failure keeps the
    OLD stop whenever the broker still shows it working (tighter is the
    fail-safe direction) and says so in the refusal text ("still resting");
    anything unverifiable raises the unverified refusal and the caller
    halts. Returns the new payload on a verified move.
    """
    account, api = _stop_api(wb)
    cid = payload['client_order_id']
    new_payload = dict(payload)
    new_payload['stop_price'] = ('%.2f' % float(new_stop)).rstrip('0').rstrip('.')
    try:
        api.replace_order(account, [{
            'client_order_id': cid, 'order_type': 'STOP_LOSS',
            'stop_price': new_payload['stop_price'],
            'quantity': payload['quantity']}])
    except Exception as exc:
        try:
            old_status = protective_stop_status(wb, payload)
        except FuturesRefused:
            raise FuturesRefused(
                'protective stop move unverified; inspect exact client ID '
                'at broker') from exc
        if old_status in ('PENDING', 'SUBMITTED'):
            raise FuturesRefused(
                'protective stop move refused; the old stop is still '
                'resting at %s' % payload['stop_price']) from exc
        raise FuturesRefused(
            'protective stop move unverified; inspect exact client ID at '
            'broker') from exc
    try:
        status = protective_stop_status(wb, new_payload)
    except FuturesRefused:
        # The move may have taken and the read may have failed, or the old
        # stop may still be the one resting. Only a verified old stop is a
        # safe place to land; anything else is unverified.
        try:
            old_status = protective_stop_status(wb, payload)
        except FuturesRefused:
            raise FuturesRefused(
                'protective stop move unverified; inspect exact client ID '
                'at broker') from None
        if old_status in ('PENDING', 'SUBMITTED'):
            raise FuturesRefused(
                'protective stop move refused; the old stop is still '
                'resting at %s' % payload['stop_price']) from None
        raise FuturesRefused(
            'protective stop move unverified; inspect exact client ID at '
            'broker') from None
    if status not in ('PENDING', 'SUBMITTED'):
        raise FuturesRefused('protective stop is not working at broker')
    return new_payload


def await_stop_exit(wb, payload, wait_s=12.0, poll_s=2.5):
    """(status, avg_price) after a stop-to-market replace, polled briefly.

    A MARKET order on a live micro fills in seconds; the caller finishes
    the book only on a FILLED read. A read that never settles returns
    ("UNVERIFIED", None) — the caller treats that as an unconfirmed exit,
    never as a confirmed one.
    """
    import time
    end = time.time() + float(wait_s)
    status, px = "UNVERIFIED", None
    while True:
        try:
            status, px = protective_stop_detail(wb, payload,
                                                allow_market=True)
        except FuturesRefused:
            status, px = "UNVERIFIED", None
        if status in ("FILLED", "CANCELLED", "REJECTED", "EXPIRED",
                      "FAILED"):
            return status, px
        if time.time() >= end:
            return status, px
        time.sleep(float(poll_s))


def execute(wb, book, order, key, note, claimed=False):
    """The whole live futures path: entry, trim, or close. Returns (ok, msg).
    Sizing is pinned to one contract on purpose — see the file docstring.

    `claimed` (12/6 audit, H1 sub-fix): the bridge's plan_exit already
    claimed this CLOSE on the main book before routing here. claim() is
    the double-sell guard, so a second claim inside execute() returns
    False — and the old code then skipped finish() entirely, leaving the
    position FILLED+closing forever after a successful futures close.
    When the caller passes claimed=True the claim it already holds is
    the one finished here; extra-account books (never claimed by
    plan_exit) still claim for themselves."""
    action = order.get("action")
    sym = str(order.get("symbol", "")).upper()
    direction = str(order.get("direction") or "").upper()
    if action == "OPEN":
        # A numeric plan in Book is NOT a protective order. The door opens on
        # EVIDENCE — futures_protection_proof.json, written only by a clean
        # live run of the fill -> stop -> verify -> cancel -> flat loop, and
        # dead the moment this file changes. It is PER SYMBOL: an MNQ call is
        # refused while only MES is proven, and vice versa, and a root the
        # bridge maps to a micro (ES -> MES, NQ -> MNQ) is judged on the micro
        # it would actually buy. protection_proof_state(symbol) says why in
        # English, so the refusal, /status and the popup all say the same thing.
        _ready, _why = protection_proof_state(sym)
        if not _ready:
            return False, ("Webull futures entry held: %s; no order was sent"
                           % _why)
        # A halted book (an earlier trade's protective stop failed or could
        # not be verified at the broker) takes no new entries until that
        # position is closed and the halt clears. Exits are never blocked
        # by the halt — closing is how the halt ends.
        _halt = book.futures_halt_reason() if book is not None else None
        if _halt:
            return False, ("Webull futures entry held: futures entries are "
                           "halted — %s; no order was sent" % _halt)
        if book is None:
            # Without the book there is nowhere to reserve the entry id or
            # arm the stop on fill — an entry here would run unprotected.
            return False, ("Webull futures entry held: no position book to "
                           "protect the fill with a broker stop; no order "
                           "was sent")
    contract = front_month(wb, sym)

    if action == "OPEN":
        side = "SELL" if direction == "SHORT" else "BUY"
        raw_px = order.get("limit")
        entry_px = _round_entry(sym, raw_px, direction)   # snap in his favour
        if entry_px is not None and raw_px is not None and float(entry_px) != float(raw_px):
            note("FUTURES  %s entry snapped to the 25-pt grid: %s -> %g"
                 % (sym, raw_px, entry_px))
        stop_px, target_px = _bracket(direction, entry_px,
                                      order.get("their_stop"),
                                      order.get("their_target"))
        if order.get("their_stop") is None or order.get("their_target") is None:
            _sl = "theirs" if order.get("their_stop") is not None                 else "yours (%g pts)" % FUT_STOP_PTS
            _tl = "theirs" if order.get("their_target") is not None                 else "yours (%g pts)" % FUT_TARGET_PTS
            note("FUTURES  %s planned levels: stop %g (%s) — rests at Webull "
                 "once the fill confirms; target %g (%s) — book-managed, no "
                 "broker order (a resting target beside the stop could "
                 "reverse the position)"
                 % (sym, stop_px, _sl, target_px, _tl))
        # THE ENTRY MUST CLEAR THE STOP. See _entry_clears_stop — the
        # round-number snap above can land the entry exactly ON the caller's
        # stop, which is a fill and an instant stop-out. Refusing costs a
        # missed trade; sending it costs a commission and a slippage for
        # nothing, and looks like a losing strategy in the journal.
        if not _entry_clears_stop(direction, entry_px, stop_px):
            _m = ("%s %s refused: the 25-pt snap put the entry at %g and the "
                  "stop is %g — same side, so it would fill and stop out on "
                  "the spot. Nothing was sent."
                  % (sym, direction, entry_px, stop_px))
            note("FUTURES  " + _m)
            return (False, _m)
        order = dict(order, their_stop=stop_px, their_target=target_px)
        # Reserve the entry's client id BEFORE the send and write it on the
        # book record: the fill re-read — and therefore the protective
        # stop — is built on this exact id, and it is the id to look for
        # at Webull if the send's answer is ambiguous.
        entry_cid = _new_client_id("sniperentry")
        try:
            oid = _place(wb, contract, side, 1, entry_px,
                         client_order_id=entry_cid)
        except FuturesRefused as e:
            raise FuturesRefused(
                "%s (entry client id %s — check Webull Orders for it "
                "before retrying)" % (e, entry_cid)) from e
        note("FUTURES  ORDER IN %s %s x1 (%s) @ %s, stop %s target %s"
             % (side, contract, oid, entry_px, stop_px, target_px))
        if book is not None:
            order = dict(order, mult=None, limit=entry_px)
            from bridge import FUT_MULT
            order["mult"] = FUT_MULT.get(sym, 1.0)
            book.entry_sent(order, {"order_id": oid, "occ": None,
                                    "limit": entry_px,
                                    "bid": None, "ask": None, "qty": 1,
                                    "fut_contract": contract,
                                    "fut_entry_cid": entry_cid})
        return True, ("futures order in: %s %s, one contract. Protective "
                      "stop %s rests at Webull as soon as the fill "
                      "confirms."
                      % (side, contract,
                         ("at %g" % stop_px) if stop_px is not None
                         else "%g pts from the fill" % FUT_STOP_PTS))

    if action in ("TRIM", "CLOSE"):
        p = (book.info(key) if book is not None else None) or {}
        held = int(p.get("qty") or 0)
        if held <= 0:
            return False, "you're not in %s, nothing to sell" % sym
        n = held if action == "CLOSE" else 1
        # Closing a short means buying back.
        side = "BUY" if int(p.get("direction") or 1) < 0 else "SELL"
        # Exit on the contract actually held, not whatever month is front
        # now — after a roll those differ, and selling the new month beside
        # a stop on the old one is two positions, not an exit.
        held_contract = p.get("fut_contract") or contract
        # A resting broker stop IS the exit. A market order beside it fills
        # now and the stop fires later, opening the reverse position — so
        # any position carrying a stop payload exits through it.
        payload = p.get("fut_stop_payload")
        if payload and p.get("fut_stop_state") in ("placing", "working",
                                                   "failed", "filled"):
            return _exit_through_stop(wb, book, key, claimed, action, n,
                                      held, held_contract, side, payload,
                                      note)
        oid = _place(wb, held_contract, side, n)
        note("FUTURES  %s %s x%d (%s)" % (side, held_contract, n, oid))
        if book is not None:
            if action == "CLOSE" and (claimed or book.claim(key)):
                book.finish(key, positions.CLOSED,
                            "closed on their call (futures)", price=None)
            elif action == "TRIM":
                book.trim(key, n, None, "their trim (futures) —")
        return True, "futures %s sent: %s x%d" % (action.lower(),
                                                  held_contract, n)

    return False, "nothing to do for futures action %r" % action


def _finish_futures_exit(book, key, claimed, why, price):
    if book is not None and (claimed or book.claim(key)):
        book.finish(key, positions.CLOSED, why, price=price)


def _exit_through_stop(wb, book, key, claimed, action, n, held, contract,
                       side, payload, note):
    """Exit a futures position whose broker protective stop is (or may be)
    resting. The stop is replaced to MARKET and the book finishes only on
    a FILLED re-read of that exact order. Anything unverifiable sends
    nothing: a second exit beside a live stop could reverse the position,
    which is worse than a late one."""
    cid = payload.get("client_order_id")
    try:
        status, px = protective_stop_detail(wb, payload, allow_market=True)
    except FuturesRefused:
        return False, ("futures %s held: the protective stop (%s) cannot "
                       "be verified at Webull, so nothing was sent — a "
                       "second exit beside a live stop could reverse the "
                       "position. Check the stop in Webull Orders; if it "
                       "is not working, close by hand."
                       % (action.lower(), cid))
    if status == "FILLED":
        _finish_futures_exit(book, key, claimed,
                             "protective stop filled at Webull (futures)",
                             px)
        return True, ("futures %s: the protective stop already filled — "
                      "you're flat" % action.lower())
    if status in ("PENDING", "SUBMITTED"):
        if n < held:
            # Partial trim: pull the stop first (confirmed CANCELLED),
            # sell, then re-arm on the remainder. Unreachable while
            # entries pin one contract; kept correct for the day sizing
            # grows.
            try:
                outcome = cancel_protective_stop(wb, payload)
            except FuturesRefused as e:
                return False, "futures trim not sent: %s" % e
            if outcome == "filled":
                try:
                    _s, px = protective_stop_detail(wb, payload,
                                                   allow_market=True)
                except FuturesRefused:
                    px = None
                _finish_futures_exit(
                    book, key, claimed,
                    "protective stop filled at Webull (futures)", px)
                return True, ("futures trim: the protective stop filled "
                              "first — you're flat")
            oid = _place(wb, contract, side, n)
            note("FUTURES  %s %s x%d (%s)" % (side, contract, n, oid))
            if book is not None:
                book.trim(key, n, None, "their trim (futures) —")
                book.arm_futures_stop(key)
            return True, ("futures trim sent: %s x%d; stop re-armed on "
                          "the rest" % (contract, n))
        try:
            outcome = request_exit_through_stop(wb, payload)
        except FuturesRefused as e:
            return False, "futures %s not sent: %s" % (action.lower(), e)
        if outcome == "filled":
            try:
                status, px = protective_stop_detail(wb, payload,
                                                   allow_market=True)
            except FuturesRefused:
                status, px = "UNVERIFIED", None
        else:
            status, px = await_stop_exit(wb, payload)
        if status == "FILLED":
            _finish_futures_exit(
                book, key, claimed,
                "closed through the protective stop (futures)", px)
            return True, ("futures %s filled through the stop: %s"
                          % (action.lower(), contract))
        if status in ("CANCELLED", "REJECTED", "EXPIRED", "FAILED"):
            if book is not None:
                book.halt_futures(
                    key,
                    "the exit order (%s) is %s at Webull and the "
                    "protective stop is gone — %s is still held with NO "
                    "stop; close it by hand" % (cid, status, contract),
                    cid)
            return False, ("futures %s failed: the exit order is %s at "
                           "Webull and the stop is gone — you are still "
                           "holding %s with NO stop. Close it by hand now."
                           % (action.lower(), status, contract))
        # Still working, or the read never settled: the market order is in
        # flight. The position stays open in the book — a later exit
        # re-reads this order and finishes it — and entries halt until it
        # resolves, so nothing new opens on top of an uncertain flat.
        if book is not None:
            book.halt_futures(
                key,
                "exit through the stop (%s) is unconfirmed at Webull — "
                "verify the fill in Webull Orders" % cid, cid)
        return True, ("futures %s sent through the stop (%s), fill not "
                      "yet confirmed — the book still shows it open; "
                      "check Webull Orders" % (action.lower(), cid))
    # CANCELLED or another terminal state: no stop rests, so a market exit
    # cannot double-exit.
    oid = _place(wb, contract, side, n)
    note("FUTURES  %s %s x%d (%s)" % (side, contract, n, oid))
    if book is not None:
        if action == "CLOSE" and (claimed or book.claim(key)):
            book.finish(key, positions.CLOSED,
                        "closed on their call (futures)", price=None)
        elif action == "TRIM":
            book.trim(key, n, None, "their trim (futures) —")
            book.arm_futures_stop(key)
    return True, "futures %s sent: %s x%d" % (action.lower(), contract, n)


# ---------------------------------------------------------------------------
# THE GATE. A Webull futures OPEN is refused until the fill -> stop -> verify ->
# cancel -> flat loop has been RUN against the live broker and left evidence.
#
# The evidence is futures_protection_proof.json, written only by a clean full
# pass of futures_protection_proof.py (G runs it; it is his own one-lot trade).
# It carries the sha256 of THIS file as it was when proven, so any later edit to
# the futures path invalidates the proof and the door closes again until it is
# re-proven. That is the point: the gate cannot be opened by flipping a boolean,
# and it cannot stay open across a change nobody re-tested.
#
# PER SYMBOL. He trades both micros — MES ($5 a point) and MNQ ($2 a point) —
# and each one is proven on its own real contract. The file holds one block per
# micro; proving MNQ leaves the MES block untouched, and a symbol with no block
# of its own is refused however well the other one went.
PROOF_FILE = "futures_protection_proof.json"
PROOF_VERSION = 2
# Every one of these must be recorded ok=true, for that symbol. A proof missing
# a step is not a proof of that step.
PROOF_STEPS = ("preflight", "entry_sent", "entry_filled", "stop_placed",
               "stop_verified", "stop_cancelled", "cancel_confirmed",
               "position_flattened", "flat_confirmed")


def _repo_file(name):
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), name)


def module_sha256(path=None):
    """sha256 of webull_futures.py exactly as it sits on disk right now."""
    h = hashlib.sha256()
    with open(path or _repo_file("webull_futures.py"), "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def proof_command(symbol):
    """The exact line G types to prove one micro. Said the same way everywhere."""
    return "python futures_protection_proof.py --symbol %s --live" % symbol


def read_proof(proof_path=None):
    """(doc, why_unreadable) — the whole proof file as a map of micro -> proof.

    The file holds ONE block per symbol, so proving MNQ never disturbs the MES
    block and vice versa. Anything unexpected reads as no proof at all.
    """
    path = proof_path or _repo_file(PROOF_FILE)
    if not os.path.exists(path):
        return {}, "missing"
    try:
        with open(path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except Exception as e:                                  # noqa: BLE001
        return {}, "%s cannot be read (%s)" % (PROOF_FILE, str(e)[:80])
    if not isinstance(doc, dict):
        return {}, "%s is not a proof document" % PROOF_FILE
    return doc, ""


def protection_proof_state(symbol, proof_path=None, module_path=None):
    """(ready, reason) — may a Webull futures OPEN go out in THIS symbol?

    The proof is per symbol: MES being proven says nothing about MNQ. `reason`
    is one plain sentence a human can act on, naming the symbol and the command
    that proves it; it reaches the refusal in execute(), /mode and the popup.
    Anything unexpected reads as NOT proven — an unreadable proof is not a
    proof.
    """
    asked = str(symbol or "").upper()
    sym = proof_symbol(asked)
    if sym is None:
        return False, ("%s is not one of the two nanos this loop has ever "
                       "been proven on (%s) — the protective stop path is "
                       "unproven for it"
                       % (asked or "that symbol", ", ".join(sorted(FUT_SPECS))))
    lead = ""
    if sym != asked:
        lead = "an %s call trades as %s here (nanos only, always), and " % (asked, sym)

    doc, why = read_proof(proof_path)
    if why == "missing":
        return False, (lead + "there is no %s — the fill/stop/verify/cancel "
                       "loop has never been run against the live broker for %s "
                       "(double-click PROVE FUTURES STOPS.bat, then %s)"
                       % (PROOF_FILE, sym, proof_command(sym)))
    if why:
        return False, lead + why + " — re-run the proof (%s)" % proof_command(sym)

    block = doc.get(sym)
    if block is None:
        proven = sorted(k for k in doc if isinstance(doc.get(k), dict))
        return False, (lead + "%s records no %s proof (it has %s) — %s"
                       % (PROOF_FILE, sym,
                          ", ".join(proven) if proven else "nothing",
                          proof_command(sym)))
    if not isinstance(block, dict):
        return False, (lead + "the %s entry in %s is not a proof document — %s"
                       % (sym, PROOF_FILE, proof_command(sym)))
    if block.get("proof_version") != PROOF_VERSION:
        return False, (lead + "the %s proof was written by a different proof "
                       "version (%r, this code wants %d) — %s"
                       % (sym, block.get("proof_version"), PROOF_VERSION,
                          proof_command(sym)))
    if str(block.get("root") or sym).upper() != sym:
        return False, (lead + "the %s entry in %s records a %s run — %s"
                       % (sym, PROOF_FILE, block.get("root"), proof_command(sym)))
    steps = block.get("steps")
    if not isinstance(steps, list) or not steps:
        return False, (lead + "the %s proof records no steps — %s"
                       % (sym, proof_command(sym)))
    seen = {}
    for st in steps:
        if not isinstance(st, dict) or not st.get("name"):
            return False, (lead + "the %s proof has a malformed step entry — %s"
                           % (sym, proof_command(sym)))
        seen[str(st.get("name"))] = st.get("ok") is True
    failed = [n for n in PROOF_STEPS if n in seen and not seen[n]]
    if failed:
        return False, (lead + "the %s proof records a FAILED step (%s) — the "
                       "loop is not proven; %s"
                       % (sym, ", ".join(failed), proof_command(sym)))
    missing = [n for n in PROOF_STEPS if n not in seen]
    if missing:
        return False, (lead + "the %s proof never got as far as %s — %s"
                       % (sym, ", ".join(missing), proof_command(sym)))
    recorded = str(block.get("module_sha256") or "")
    try:
        current = module_sha256(module_path)
    except Exception as e:                                  # noqa: BLE001
        return False, (lead + "cannot hash webull_futures.py to check the %s "
                       "proof (%s)" % (sym, str(e)[:60]))
    if recorded != current:
        return False, (lead + "webull_futures.py has changed since the %s proof "
                       "was taken (proved %s, now %s) — the futures path is "
                       "unproven again; %s"
                       % (sym, recorded[:12] or "nothing", current[:12],
                          proof_command(sym)))
    return True, (lead + "%s proved on %s (%s)"
                  % (sym, block.get("written_at") or "an unknown date",
                     block.get("contract") or "a front-month contract"))


def protective_entries_ready(symbol):
    """True only when THIS micro's live-broker proof exists, passed and still
    applies. There is no symbol-less form: MES proven is not MNQ proven."""
    return protection_proof_state(symbol)[0]


def protective_entries_reason(symbol):
    """The one sentence behind protective_entries_ready(symbol), for humans."""
    return protection_proof_state(symbol)[1]


def protection_proof_summary(proof_path=None, module_path=None):
    """(both nanos ready, one short sentence about both) — the read-only line
    /mode ships and the popup shows. Per-symbol truth stays in
    protective_entries_ready(symbol); this only reports it in one string, so a
    popup can never mean something the refusal does not."""
    syms = sorted(FUT_TRADED)
    states = [(s, protection_proof_state(s, proof_path, module_path))
              for s in syms]
    shut = [s for s, (ok, _why) in states if not ok]
    if not shut:
        return True, "; ".join("%s: %s" % (s, why) for s, (_ok, why) in states)
    if read_proof(proof_path)[1] == "missing":
        return False, ("neither %s is proven — there is no %s; double-click "
                       "PROVE FUTURES STOPS.bat, then %s and %s"
                       % (" nor ".join(syms), PROOF_FILE,
                          proof_command(syms[0]), proof_command(syms[1])))
    return False, "; ".join("%s: %s" % (s, why) for s, (ok, why) in states
                            if not ok)
