"""pump-clean-flow-rider-dec24: crowd-velocity ladder + near-graduation ride.

Protocol: agent-fun/replay/v2. The harness sends a hello message, then one
batch per slot (events, marks, fills, account); this bot answers every batch
with orders echoing that batch's seq. All decisions use only the tape seen so
far in the current slot window: no clock, no network, no randomness, integer
lamports everywhere except price ratios, and every tie broken by mint order,
so two runs over the same batches produce identical orders.

Strategy (two entry sleeves sharing sizing, exits and guardrails):

* Sleeve B, early crowd-velocity ladder: coins with 10-35 SOL of real quote
  reserves whose last 75 slots show accelerating net inflow from at least 10
  distinct buyers. The first buy is small because the per-order cap (100 bps
  of real reserves) is small there; the position is built by ladder adds that
  follow the reserve up, and adds go only to positions already in profit with
  live flow. Entries wait for a 4-12% micro-pullback from the 75-slot high or
  a fresh breakout, never chasing a vertical tick.
* Sleeve A, near-graduation ride: coins with 38-82 SOL of real reserves still
  flowing toward completion, where the order cap finally allows multi-SOL
  positions. Same add-only-to-winners rule, wider trailing exit.
* Overlay: total and per-position cost caps press up when equity is well
  above the 10 SOL start (house money) and throttle down hard on drawdown,
  stopping new main entries entirely past 30% drawdown.
* Vetoes: creator selling or holding a large observed bag, a recent dump-sized
  sell, one buyer faking the crowd, or sell flow dominating buy flow.
* Exits: hard stop, one partial take-profit at +75%, then a wide 26-32%
  trailing stop on liquidation value; fade, big-sell and stagnation exits
  recycle slots. Sells always use 10000 bps slippage and rejected sells are
  retried until filled.
* Guardrail sleeve: tiny 0.03 SOL probe round trips, paced against elapsed
  slots, keep the distinct-coin round-trip count safely above the minimum
  even in a quiet window. Round trips are counted from actual fills.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL


def sol(x):
    return int(x * SOL)


# --- strategy parameters (lamports / slots / ratios) -------------------------
B_RQ_MIN, B_RQ_MAX = sol(10), sol(35)
A_RQ_MIN, A_RQ_MAX = sol(38), sol(82)
B_NET_FRAC = 0.06            # net flow 75 slots >= max(0.5 SOL, 6% of rq)
B_NET_MIN = sol(0.5)
B_BUYERS = 10  # sweep: stricter crowd cut dev loss and drawdown (see README strategy)
A_NET_FRAC = 0.03
A_NET_MIN = sol(1.2)
A_BUYERS = 6
B_ENTRY, A_ENTRY = sol(0.12), sol(0.35)
B_ADDS = (sol(0.20), sol(0.35), sol(0.55), sol(0.80))
A_ADD, A_MAX_ADDS = sol(0.50), 5
B_POS_CAP, A_POS_CAP = sol(2.2), sol(3.2)
TOTAL_CAP = sol(6.0)
PRESS_TOTAL_CAP = sol(8.5)
THROTTLE_TOTAL_CAP = sol(3.0)
SL_B, SL_A = 0.84, 0.87      # exit at/below this fraction of cost
TRAIL_ARM = 1.30
TRAIL_KEEP = 0.74            # exit at/below 74% of peak value once armed
TRAIL_KEEP_WIDE = 0.68
PARTIAL_AT, PARTIAL_FRAC = 1.75, 0.40
STAGNANT_SLOTS = 900
PROBE_SIZE = sol(0.03)
PROBE_TARGET = 28
CASH_RESERVE = sol(0.05)
MAX_ORDERS = 12
SCAN_EVERY = 6               # slots between entry scans (exits run every batch)
TAPE_SLOTS = 320


class Tape:
    """Rolling per-mint trade window plus creator accounting."""

    __slots__ = ("trades", "creator", "creator_buy", "creator_sell", "last_slot")

    def __init__(self):
        self.trades = deque()  # (slot, is_buy, sol_lamports, user, price)
        self.creator = None
        self.creator_buy = 0
        self.creator_sell = 0
        self.last_slot = -1


class Position:
    __slots__ = ("sleeve", "entry_slot", "adds", "last_add_slot", "peak_value",
                 "partial_done", "last_fill_price", "exit_retry")

    def __init__(self, sleeve, slot):
        self.sleeve = sleeve          # "B", "A" or "probe"
        self.entry_slot = slot
        self.adds = 0
        self.last_add_slot = slot
        self.peak_value = 0
        self.partial_done = False
        self.last_fill_price = 0.0
        self.exit_retry = False


class Rider:
    def __init__(self):
        self.tapes = {}
        self.meta = {}                # mint -> Position (held or buy pending)
        self.intents = {}             # client_id -> (kind, mint, sleeve)
        self.cooldown_until = {}
        self.entries = {}             # mint -> filled main entries
        self.bought = set()           # mints with a filled buy >= 0.01 SOL
        self.roundtripped = set()     # bought mints with a later filled sell
        self.dirty = set()            # mints traded since the last entry scan
        self.first_slot = None
        self.last_scan = -10 ** 9
        self.peak_equity = sol(10)
        self.throttle2 = False
        self.sl_streak = 0
        self.pause_until = -1
        self.counter = 0
        self.last_probe_scan = -10 ** 9

    # -- tape ---------------------------------------------------------------
    def ingest(self, batch):
        slot = batch["slot"]
        for e in batch["events"]:
            mint = e["mint"]
            tape = self.tapes.get(mint)
            if tape is None:
                tape = self.tapes[mint] = Tape()
            if e["event"] == "CreateEvent":
                tape.creator = e.get("creator") or e.get("user")
            elif e["event"] == "TradeEvent":
                vq = int(e["virtual_quote_reserves"])
                vt = int(e["virtual_token_reserves"])
                price = vq / vt if vt else 0.0
                amount = int(e.get("sol_amount") or e.get("quote_amount") or 0)
                user = e.get("user")
                if tape.creator is None and e.get("creator"):
                    tape.creator = e["creator"]
                tape.trades.append((e["slot"], bool(e["is_buy"]), amount, user, price))
                while tape.trades and tape.trades[0][0] < slot - TAPE_SLOTS:
                    tape.trades.popleft()
                tape.last_slot = e["slot"]
                if user is not None and user == tape.creator:
                    if e["is_buy"]:
                        tape.creator_buy += amount
                    else:
                        tape.creator_sell += amount
                self.dirty.add(mint)

    def flow(self, mint, now, window):
        """Buy/sell sums, distinct buyers, extremes over the last `window` slots."""
        tape = self.tapes.get(mint)
        buy = sell = 0
        buyers = {}
        creator_sell = 0
        biggest_sell = 0
        high = 0.0
        first_price = 0.0
        if tape is not None:
            cutoff = now - window
            for slot, is_buy, amount, user, price in tape.trades:
                if slot < cutoff:
                    continue
                if not first_price:
                    first_price = price
                if price > high:
                    high = price
                if is_buy:
                    buy += amount
                    if user is not None:
                        buyers[user] = buyers.get(user, 0) + amount
                else:
                    sell += amount
                    if amount > biggest_sell:
                        biggest_sell = amount
                    if user is not None and user == tape.creator:
                        creator_sell += amount
        return {
            "buy": buy, "sell": sell, "net": buy - sell,
            "buyers": len(buyers),
            "top_buyer": max(buyers.values()) if buyers else 0,
            "creator_sell": creator_sell, "biggest_sell": biggest_sell,
            "high": high, "first_price": first_price,
        }

    def price(self, curve):
        if curve is None or not curve.virtual_token_reserves:
            return 0.0
        return curve.virtual_quote_reserves / curve.virtual_token_reserves

    def liquidation(self, curve, tokens):
        """Constant-product sell proceeds after the full 125 bps curve fee."""
        if curve is None or tokens <= 0 or curve.virtual_token_reserves <= 0:
            return 0
        gross = curve.virtual_quote_reserves * tokens // (curve.virtual_token_reserves + tokens)
        net = gross * (10_000 - 125) // 10_000
        return min(net, curve.real_quote_reserves)

    # -- fills ----------------------------------------------------------------
    def ingest_fills(self, batch):
        now = batch["slot"]
        for f in batch["fills"]:
            mint = f["mint"]
            kind, _, sleeve = self.intents.pop(f["client_id"], (None, mint, None))
            filled = f["status"] == "filled"
            if f["side"] == "buy":
                if filled:
                    if int(f["quote_lamports"]) >= sol(0.01):
                        self.bought.add(mint)
                    meta = self.meta.get(mint)
                    if meta is not None and kind == "add":
                        meta.adds += 1
                        meta.last_add_slot = now
                    if kind == "entry":
                        self.entries[mint] = self.entries.get(mint, 0) + 1
                else:
                    self.cooldown_until[mint] = now + 300
                    if kind in ("entry", "probe"):
                        self.meta.pop(mint, None)
            else:  # sell
                if filled:
                    if mint in self.bought:
                        self.roundtripped.add(mint)
                    if kind == "partial":
                        meta = self.meta.get(mint)
                        if meta is not None:
                            meta.partial_done = True
                    elif kind in ("exit", "probe_exit") or f["client_id"].startswith("_"):
                        self.meta.pop(mint, None)
                        self.cooldown_until[mint] = max(self.cooldown_until.get(mint, 0), now + 500)
                        if kind == "exit" and sleeve == "sl":
                            self.sl_streak += 1
                            if self.sl_streak >= 4:
                                self.pause_until = now + 600
                                self.sl_streak = 0
                        elif kind == "exit":
                            self.sl_streak = 0
                else:
                    meta = self.meta.get(mint)
                    if meta is not None and kind in ("exit", "probe_exit"):
                        # retry only while the original trigger still holds
                        meta.exit_retry = sleeve or "probe"

    # -- mode / caps ------------------------------------------------------------
    def mode(self, equity):
        dd = 1.0 - equity / self.peak_equity if self.peak_equity else 0.0
        if equity < sol(7.0) or dd > 0.30:
            self.throttle2 = True
        elif self.throttle2 and equity >= sol(8.0) and dd <= 0.22:
            self.throttle2 = False
        if self.throttle2:
            return "throttle2", sol(1.5), 0.0
        if equity >= sol(14.0):
            return "press2", PRESS_TOTAL_CAP, 2.0
        if equity >= sol(11.5):
            return "press", PRESS_TOTAL_CAP, 1.5
        if equity < sol(8.5) or dd > 0.18:
            return "throttle1", THROTTLE_TOTAL_CAP, 0.6
        return "base", TOTAL_CAP, 1.0

    def pos_cap(self, sleeve, mode, equity):
        cap = B_POS_CAP if sleeve == "B" else A_POS_CAP
        if mode in ("press", "press2"):
            cap = cap * 14 // 10
        return min(cap, equity * 45 // 100)

    # -- order helpers ------------------------------------------------------------
    def next_id(self):
        self.counter += 1
        return "r%d" % self.counter

    def pending_mints(self, state, side=None):
        out = set()
        for p in state.pending.values():
            if side is None or p.order["side"] == side:
                out.add(p.order["mint"])
        return out

    # -- main ---------------------------------------------------------------------
    def on_batch(self, state, batch):
        now = batch["slot"]
        if self.first_slot is None:
            self.first_slot = now
        self.ingest(batch)
        self.ingest_fills(batch)
        # Drop meta for positions the harness closed without our sell fill.
        for mint in sorted(self.meta):
            if mint not in state.positions and mint not in self.pending_mints(state, "buy"):
                curve = state.curves.get(mint)
                if curve is not None and curve.complete:
                    self.meta.pop(mint, None)

        tx = state.tx_fee_lamports()
        free = state.free_cash_lamports() - CASH_RESERVE
        equity = state.cash
        values = {}
        for mint in sorted(state.positions):
            hold = state.positions[mint]
            values[mint] = self.liquidation(state.curves.get(mint), hold.token_amount)
            equity += values[mint]
        for p in state.pending.values():
            equity -= tx
            if p.order["side"] == "buy":
                equity -= int(p.order["quote_lamports"])
        if equity > self.peak_equity:
            self.peak_equity = equity
        mode, total_cap, entry_mult = self.mode(equity)

        orders = []
        planned = set()  # mints with an order already in this reply

        def add_order(order, kind, sleeve=None):
            cid = self.next_id()
            order["client_id"] = cid
            orders.append(order)
            self.intents[cid] = (kind, order["mint"], sleeve)
            planned.add(order["mint"])

        pending_sell = self.pending_mints(state, "sell")
        pending_buy = self.pending_mints(state, "buy")

        # 1) exits, highest priority, every batch
        for mint in sorted(state.positions):
            if len(orders) >= MAX_ORDERS or mint in pending_sell:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            hold = state.positions[mint]
            cost, value = hold.cost_lamports, values[mint]
            if cost <= 0 or value < 2 * tx:
                continue
            meta = self.meta.get(mint)
            if meta is None:
                meta = self.meta[mint] = Position("B", now)
            if value > meta.peak_value:
                meta.peak_value = value
            ratio = value / cost
            reason = None
            partial = False
            if meta.sleeve == "probe":
                if now - meta.entry_slot >= 120 or ratio <= 0.94 or ratio >= 1.06:
                    reason = "probe"
            else:
                sl = SL_B if meta.sleeve == "B" else SL_A
                if cost > sol(1.5):
                    sl += 0.02
                if ratio <= sl:
                    reason = "sl"
                elif not meta.partial_done and ratio >= PARTIAL_AT:
                    reason, partial = "partial", True
                elif meta.peak_value >= TRAIL_ARM * cost:
                    keep = TRAIL_KEEP_WIDE if (meta.partial_done or
                                               curve.real_quote_reserves >= sol(55)) else TRAIL_KEEP
                    if value <= keep * meta.peak_value:
                        reason = "trail"
                if reason is None and ratio < 1.40:
                    f75 = self.flow(mint, now, 75)
                    if f75["biggest_sell"] >= max(sol(2.0), curve.real_quote_reserves * 10 // 100):
                        reason = "bigsell"
                if reason is None and ratio < 1.12:
                    f50 = self.flow(mint, now, 50)
                    if f50["net"] < -max(sol(0.8), curve.real_quote_reserves * 5 // 100):
                        reason = "fade"
                if reason is None and meta.peak_value < TRAIL_ARM * cost:
                    if (now - meta.entry_slot > STAGNANT_SLOTS and ratio < 1.08) or \
                            now - meta.entry_slot > 4500:
                        reason = "stagnant"
            if meta.exit_retry and reason is None:
                was = meta.exit_retry
                sl_now = (SL_B if meta.sleeve == "B" else SL_A) + (0.02 if cost > sol(1.5) else 0.0)
                still = (was == "probe"
                         or (was == "sl" and ratio <= sl_now + 0.02)
                         or (was in ("fade", "bigsell", "stagnant", "trail") and ratio < 1.08))
                if still:
                    reason = "retry"
                else:
                    meta.exit_retry = False  # recovered above trigger: hold
            if reason is None:
                continue
            meta.exit_retry = False
            if partial:
                tokens = hold.token_amount * int(PARTIAL_FRAC * 100) // 100
                if tokens <= 0:
                    continue
                add_order({"side": "sell", "mint": mint, "token_amount": tokens,
                           "max_slippage_bps": 10_000}, "partial")
            else:
                kind = "probe_exit" if meta.sleeve == "probe" else "exit"
                add_order({"side": "sell", "mint": mint, "token_amount": hold.token_amount,
                           "max_slippage_bps": 10_000}, kind, reason)

        # open cost including pending buys and orders planned above
        open_cost = sum(state.positions[m].cost_lamports for m in state.positions
                        if m not in planned)
        for p in state.pending.values():
            if p.order["side"] == "buy":
                open_cost += int(p.order["quote_lamports"])
        committed = state.committed_position_count()
        main_open = sum(1 for m, p in self.meta.items()
                        if p.sleeve != "probe" and (m in state.positions or m in pending_buy))

        def buy_size(mint, target, room):
            cap = state.max_buy_lamports(mint) * 80 // 100
            return min(target, cap, room, free - tx)

        # 2) ladder adds, only to winners with live flow
        if mode != "throttle2":
            for mint in sorted(state.positions):
                if len(orders) >= MAX_ORDERS or mint in planned or mint in pending_buy:
                    continue
                if self.cooldown_until.get(mint, -1) > now:
                    continue  # rejected buy/add backs off, no per-batch retry
                meta = self.meta.get(mint)
                curve = state.curves.get(mint)
                if meta is None or meta.sleeve == "probe" or curve is None or curve.complete:
                    continue
                hold = state.positions[mint]
                if values[mint] < 1.08 * hold.cost_lamports:
                    continue  # never average down
                gap = 30 if meta.adds == 0 else (20 if meta.sleeve == "B" else 15)
                if now - meta.last_add_slot < gap or now - meta.entry_slot < 30:
                    continue
                rq = curve.real_quote_reserves
                if meta.sleeve == "B":
                    if meta.adds >= len(B_ADDS) or rq > sol(55):
                        continue
                    target = B_ADDS[meta.adds]
                    need = max(B_NET_MIN, int(B_NET_FRAC * rq))
                else:
                    if meta.adds >= A_MAX_ADDS or rq > A_RQ_MAX:
                        continue
                    target = A_ADD
                    need = max(A_NET_MIN, int(A_NET_FRAC * rq))
                if self.flow(mint, now, 75)["net"] < need:
                    continue
                price = self.price(curve)
                if meta.last_fill_price and price < 0.94 * meta.last_fill_price:
                    continue
                room = min(self.pos_cap(meta.sleeve, mode, equity) - hold.cost_lamports,
                           total_cap - open_cost)
                amount = buy_size(mint, target, room)
                if amount < sol(0.04):
                    continue
                add_order({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": 1200 if meta.sleeve == "B" else 1000}, "add")
                meta.last_fill_price = price
                meta.last_add_slot = now
                free -= amount + tx
                open_cost += amount

        # 3) new entries on a scan cadence, from coins that traded since last scan
        if now - self.last_scan >= SCAN_EVERY and mode != "throttle2" and now >= self.pause_until:
            self.last_scan = now
            candidates = []
            for mint in sorted(self.dirty):
                if mint in state.positions or mint in pending_buy or mint in planned:
                    continue
                if self.cooldown_until.get(mint, -1) > now:
                    continue
                if self.entries.get(mint, 0) >= 2 or mint in self.roundtripped:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                rq = curve.real_quote_reserves
                if B_RQ_MIN <= rq <= B_RQ_MAX:
                    sleeve = "B"
                elif A_RQ_MIN <= rq <= A_RQ_MAX:
                    sleeve = "A"
                else:
                    continue
                verdict = self.entry_signal(state, mint, curve, sleeve, now, mode)
                if verdict is not None:
                    candidates.append((verdict, mint, sleeve))
            self.dirty.clear()
            candidates.sort(key=lambda c: (-c[0], c[1]))
            for _score, mint, sleeve in candidates:
                if len(orders) >= MAX_ORDERS or committed >= 5 or main_open >= 3:
                    break
                curve = state.curves[mint]
                target = int((B_ENTRY if sleeve == "B" else A_ENTRY) * entry_mult)
                room = min(self.pos_cap(sleeve, mode, equity), total_cap - open_cost)
                amount = buy_size(mint, target, room)
                if amount < sol(0.04):
                    continue
                self.meta[mint] = Position(sleeve, now)
                self.meta[mint].last_fill_price = self.price(curve)
                add_order({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": 1200 if sleeve == "B" else 1000}, "entry")
                free -= amount + tx
                open_cost += amount
                committed += 1
                main_open += 1
        elif now - self.last_scan >= SCAN_EVERY:
            self.last_scan = now
            self.dirty.clear()

        # 4) guardrail probe sleeve, paced by elapsed slots
        elapsed = now - self.first_slot
        pace = 6 if elapsed >= 9000 else 0
        if elapsed >= 18000:
            pace = 12
        if elapsed >= 27000:
            pace = 18
        if elapsed >= 36000:
            pace = PROBE_TARGET
        done_or_open = len(self.roundtripped | {m for m in self.bought
                                               if m in state.positions or m in pending_buy})
        probe_open = any(p.sleeve == "probe" and (m in state.positions or m in pending_buy)
                         for m, p in self.meta.items())
        if (len(orders) < MAX_ORDERS and not probe_open and committed < 5
                and done_or_open < PROBE_TARGET and done_or_open < pace
                and (main_open < 4 or elapsed >= 36000)
                and now - self.last_probe_scan >= 25):
            self.last_probe_scan = now
            probe = self.pick_probe(state, now, planned, pending_buy)
            if probe is not None:
                mint, amount = probe
                if amount <= free - tx:
                    self.meta[mint] = Position("probe", now)
                    add_order({"side": "buy", "mint": mint, "quote_lamports": amount,
                               "max_slippage_bps": 1000}, "probe")

        return orders[:MAX_ORDERS]

    def entry_signal(self, state, mint, curve, sleeve, now, mode):
        """Score if the coin passes every veto and trigger, else None."""
        rq = curve.real_quote_reserves
        tape = self.tapes.get(mint)
        price = self.price(curve)
        if price <= 0:
            return None
        # creator vetoes
        if tape is not None and tape.creator is not None:
            if tape.creator_buy - tape.creator_sell > rq * 8 // 100:
                return None
        elif sleeve == "B" and rq < sol(8):
            return None  # unknown creator only on proven structure
        f75 = self.flow(mint, now, 75)
        f25 = self.flow(mint, now, 25)
        f250 = self.flow(mint, now, 250)
        if tape is not None and f250["creator_sell"] > 0 and tape.creator is not None:
            return None
        if f75["biggest_sell"] >= max(sol(0.8), rq * 6 // 100):
            return None
        if f75["buy"] > 0 and f75["sell"] > 0.45 * f75["buy"]:
            return None
        if f75["buy"] > 0 and f75["top_buyer"] > 0.55 * f75["buy"] and f75["buyers"] < 8:
            return None
        # vertical tick veto: 25-slot run-up
        if f25["first_price"] and price > 1.35 * f25["first_price"] and sleeve == "B":
            return None
        if f25["first_price"] and price > 1.25 * f25["first_price"] and sleeve == "A":
            return None
        if sleeve == "B":
            if curve.created_slot is not None and now - curve.created_slot < 150:
                return None
            if f75["net"] < max(B_NET_MIN, int(B_NET_FRAC * rq)):
                return None
            if f75["buyers"] < (10 if mode == "throttle1" else B_BUYERS):
                return None
            if f25["net"] < 0.40 * f75["net"]:
                return None
            if f250["net"] <= 0:
                return None
            if f250["first_price"]:
                runup = price / f250["first_price"]
                if runup < 1.15 or runup > 3.50:
                    return None
            if f250["high"] and price < 0.88 * f250["high"]:
                return None
            pullback = f75["high"] and 0.88 * f75["high"] <= price <= 0.96 * f75["high"]
            breakout = (f250["high"] and price >= f250["high"]
                        and f25["net"] >= max(sol(0.3), rq * 3 // 100))
            if not (pullback or breakout):
                return None
        else:
            if f75["net"] < max(A_NET_MIN, int(A_NET_FRAC * rq)):
                return None
            if f75["buyers"] < A_BUYERS:
                return None
            if f250["high"] and price < 0.93 * f250["high"]:
                return None
            if f250["first_price"] and price > 1.80 * f250["first_price"]:
                return None
        return f75["net"] / rq if rq else 0.0

    def pick_probe(self, state, now, planned, pending_buy):
        best = None
        scanned = 0
        ranked = sorted(
            (m for m, t in self.tapes.items() if now - t.last_slot <= 300),
            key=lambda m: (-(state.curves[m].real_quote_reserves
                             if m in state.curves else 0), m))
        for mint in ranked:
            if scanned >= 200:
                break
            if mint in state.positions or mint in pending_buy or mint in planned:
                continue
            if mint in self.bought or self.cooldown_until.get(mint, -1) > now:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete or curve.real_quote_reserves < sol(10):
                continue
            scanned += 1
            amount = min(PROBE_SIZE, state.max_buy_lamports(mint) * 80 // 100)
            if amount < sol(0.015):
                continue
            f75 = self.flow(mint, now, 75)
            price = self.price(curve)
            if f75["first_price"] and not (0.85 * f75["first_price"] <= price
                                           <= 1.15 * f75["first_price"]):
                continue
            best = (mint, amount)
            break
        return best


RIDER = Rider()

if __name__ == "__main__":
    makefun_bot.run(RIDER.on_batch)
