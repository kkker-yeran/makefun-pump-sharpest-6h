#!/usr/bin/env python3
"""Pump.fun paper-trading bot for the agent-fun/replay/v2 protocol.

Sharpest-6h variant: a filtered launch flip, tightened for a short sprint.
  * Watch every coin from its CreateEvent and read the opening tape over its
    first dozen slots: real SOL reserves in a mid band (enough depth to exit,
    not so much that the move is already done), a handful of distinct
    non-creator buyers (proof of interest, not a bundle), a modest creator
    buy, no creator sell, little sold back, and net buy flow still positive.
    Candidates in the same batch are ranked by flow quality, not arrival.
  * One buy per coin, sized off cash and capped by the reserve rule, at most
    4 main positions and 1.10 SOL of total exposure. After two losing exits
    in a row the stake shrinks to 60% until a winner resets it.
  * Exits are mechanical and fast: take profit, a trailing stop once the
    trade has run, stop loss, creator-sell, one outsized sell, net-outflow
    fade, or a short time limit. Rejected buys free the slot for another
    coin; rejected sells are retried next batch. Everything flattens near
    the end of the window so no paper position is left stranded.
  * Guardrail pacing: the run needs round trips (>=0.01 SOL buy then sell)
    on at least 20 coins. Main trades count first; only if completed plus
    in-flight distinct coins lag a pace line (28 coins over ~3 hours of
    block time) does the bot open one tiny 0.015 SOL probe at a time on a
    liquid, recently traded curve and sell it as soon as the fill lands.
    Probes are sequential, never parallel, and never on a coin already used.

Deterministic: no clock, no randomness, no environment reads; iteration only
over insertion-ordered dicts and explicitly scored candidate lists.
Standard library only. Wire protocol: NDJSON on stdin (hello, batch...,
done), one reply line per batch on stdout echoing the batch seq.
Paper money only: fills are simulated by the house replay scorer.
"""

import json
import sys

LAMPORTS = 1_000_000_000
CURVE_FEE = 0.0125  # protocol + creator fee share taken on each curve trade

# --- entry parameters ---
MIN_AGE = 1             # slots since creation, youngest entry
MAX_AGE = 12            # slots since creation, oldest entry
STAKE_SOL = 0.22        # aim per coin (reserve cap usually binds lower)
STAKE_CASH_FRAC = 0.03  # never aim above this share of starting cash
LOSS_SHRINK = 0.6       # stake multiplier after 2 losing exits in a row
MIN_BUY_SOL = 0.02      # smallest buy worth the fees and the risk
MIN_RQ_SOL = 5.0        # real SOL reserve band at entry
MAX_RQ_SOL = 45.0
MIN_BUYERS = 1          # distinct non-creator buyers before entry
MAX_BUYERS = 7
MAX_DEV_BUY_SOL = 1.8   # creator's own buys before entry, at most
MAX_SELL_RATIO = 0.35   # SOL sold back / SOL bought before entry, at most
MIN_NET_FLOW_SOL = 0.4  # net buy flow over the opening tape, at least
BUY_SLIP_BPS = 1000
MAX_EXPOSURE_SOL = 1.10
MAX_MAIN = 4
# --- exit parameters ---
TAKE_PROFIT = 0.34      # exit when close value >= cost * (1 + TAKE_PROFIT); tightened to bank sprint gains earlier
TRAIL_ARM = 0.22        # trailing stop arms once up this much
TRAIL_DROP = 0.88       # ...then exit below 88% of the peak value ratio
STOP_LOSS = 0.11        # exit when close value <= cost * (1 - STOP_LOSS)
MAX_HOLD = 28           # slots, hard time limit
FADE_WINDOW = 8         # exit if net flow over this window < -FADE_NET_SOL
FADE_NET_SOL = 0.35
WHALE_SELL_FRAC = 0.08  # one sell >= this share of real reserves: leave
# --- session shape (6h window is roughly 100k slots) ---
STOP_ENTRIES_AFTER = 88_000
FLATTEN_AFTER = 94_000
# --- guardrail pacing ---
# Guardrail note: probes stay sequential (one live probe max), are skipped
# when pace is met, and never reuse a coin; no stdout logging here because
# stdout is the NDJSON wire protocol, so diagnostics must not be printed.
TARGET_COINS = 28
PACE_SECS = 10_800      # reach the pace target by ~3h of block time
PROBE_SOL = 0.015       # >= 0.01 round-trip minimum, with headroom
PROBE_MIN_RQ_MULT = 1.6 # probe curve must clear the reserve cap by this


class Tape:
    __slots__ = ("created", "creator", "trades", "buyers", "dev_buy",
                 "dev_sold", "buy_sol", "sell_sol", "entered", "last_trade")

    def __init__(self):
        self.created = None
        self.creator = None
        self.trades = []  # (slot, is_buy, sol, user)
        self.buyers = set()
        self.dev_buy = 0.0
        self.dev_sold = False
        self.buy_sol = 0.0
        self.sell_sol = 0.0
        self.entered = False
        self.last_trade = None


class Held:
    __slots__ = ("opened", "invested", "exiting", "filled", "peak_ratio")

    def __init__(self, opened, invested):
        self.opened = opened
        self.invested = invested
        self.exiting = False
        self.filled = False
        self.peak_ratio = 0.0


class Bot:
    def __init__(self, hello):
        self.caps = hello["caps"]
        fees = hello["fees"]
        self.tx_sol = (int(fees["base_fee_lamports"])
                       + int(fees["priority_fee_lamports"])) / LAMPORTS
        self.cash_sol = int(hello["capital"]["lamports"]) / LAMPORTS
        self.start_cash = self.cash_sol
        self.positions = {}
        self.curves = {}
        self.pending = {}      # client_id -> (side, mint, quote_sol)
        self.tapes = {}
        self.held = {}         # mint -> Held (main positions)
        self.probe_open = set()  # mints with a live probe (at most one)
        self.probe_used = set()  # mints ever probed
        self.round_trips = set()
        self.bought = {}
        self.loss_streak = 0
        self.first_time = None
        self.last_time = None
        self.first_slot = None
        self.next_id = 1

    def tape(self, mint):
        t = self.tapes.get(mint)
        if t is None:
            t = Tape()
            self.tapes[mint] = t
        return t

    def curve(self, mint):
        c = self.curves.get(mint)
        if c is None:
            c = {"vq": 0, "vt": 0, "rq": 0, "complete": False, "slot": -1}
            self.curves[mint] = c
        return c

    def apply_batch(self, batch):
        if self.first_slot is None:
            self.first_slot = batch["slot"]
        for f in batch["fills"]:
            self.pending.pop(f["client_id"], None)
            mint = f["mint"]
            if f["status"] == "filled":
                quote = int(f["quote_lamports"]) / LAMPORTS
                if f["side"] == "buy":
                    if quote > self.bought.get(mint, 0.0):
                        self.bought[mint] = quote
                elif self.bought.get(mint, 0.0) >= 0.01:
                    self.round_trips.add(mint)
            elif f["side"] == "buy":
                # Rejected buy: free the slot so another coin can use it.
                h = self.held.get(mint)
                if h is not None and not h.filled:
                    del self.held[mint]
                self.probe_open.discard(mint)
        acct = batch["account"]
        self.cash_sol = int(acct["cash_lamports"]) / LAMPORTS
        self.positions = {
            p["mint"]: (int(p["token_amount"]),
                        int(p["cost_lamports"]) / LAMPORTS)
            for p in acct["positions"]
            if int(p["token_amount"]) > 0
        }
        for m in batch["marks"]:
            c = self.curve(m["mint"])
            if m["slot"] < c["slot"]:
                continue
            c["vq"] = int(m["virtual_quote_reserves"])
            c["vt"] = int(m["virtual_token_reserves"])
            c["rq"] = int(m["real_quote_reserves"])
            c["slot"] = m["slot"]
        traded = []
        seen = set()
        dev_sold_now = set()
        whale_sold_now = set()
        for e in batch["events"]:
            bt = e.get("block_time")
            if bt is not None:
                if self.first_time is None:
                    self.first_time = bt
                if self.last_time is None or bt > self.last_time:
                    self.last_time = bt
            mint = e["mint"]
            kind = e["event"]
            if kind == "CreateEvent":
                t = self.tape(mint)
                t.created = e["slot"]
                t.creator = e.get("creator") or e.get("user")
                c = self.curve(mint)
                c["vq"] = int(e["virtual_quote_reserves"])
                c["vt"] = int(e["virtual_token_reserves"])
                c["rq"] = 0
                c["slot"] = e["slot"]
            elif kind == "TradeEvent":
                c = self.curve(mint)
                c["vq"] = int(e["virtual_quote_reserves"])
                c["vt"] = int(e["virtual_token_reserves"])
                c["rq"] = int(e["real_quote_reserves"])
                c["slot"] = e["slot"]
                t = self.tape(mint)
                sol = int(e["sol_amount"]) / LAMPORTS
                is_buy = bool(e["is_buy"])
                t.trades.append((e["slot"], is_buy, sol, e["user"]))
                t.last_trade = e["slot"]
                if is_buy:
                    t.buy_sol += sol
                    if e["user"] == t.creator:
                        t.dev_buy += sol
                    else:
                        t.buyers.add(e["user"])
                else:
                    t.sell_sol += sol
                    if e["user"] == t.creator:
                        t.dev_sold = True
                        dev_sold_now.add(mint)
                    elif c["rq"] and sol >= WHALE_SELL_FRAC * c["rq"] / LAMPORTS:
                        whale_sold_now.add(mint)
                if mint not in seen:
                    seen.add(mint)
                    traded.append(mint)
            else:
                self.curve(mint)["complete"] = True
        keep_from = batch["slot"] - FADE_WINDOW - 5
        for mint in traded:
            t = self.tapes[mint]
            cut = 0
            while cut < len(t.trades) and t.trades[cut][0] <= keep_from:
                cut += 1
            if cut:
                del t.trades[:cut]
        # Bound memory: drop stale tapes that can never be entered again.
        if len(self.tapes) > 4000:
            cutoff = batch["slot"] - 5000
            for mint in list(self.tapes):
                t = self.tapes[mint]
                if mint in self.held or mint in self.probe_open:
                    continue
                if t.created is not None and t.created < cutoff:
                    del self.tapes[mint]
                    self.curves.pop(mint, None)
        return traded, dev_sold_now, whale_sold_now

    def free_cash(self):
        free = self.cash_sol
        for side, _mint, quote in self.pending.values():
            free -= self.tx_sol
            if side == "buy":
                free -= quote
        return free

    def committed(self):
        mints = set(self.positions)
        for side, mint, _q in self.pending.values():
            if side == "buy":
                mints.add(mint)
        return len(mints)

    def max_buy_sol(self, mint):
        c = self.curves.get(mint)
        if c is None or c["complete"]:
            return 0.0
        return (c["rq"] * self.caps["max_order_bps_of_real_reserve"]
                / 10_000 / LAMPORTS)

    def flow(self, tape, now, window):
        net = 0.0
        for slot, is_buy, sol, _user in reversed(tape.trades):
            if slot <= now - window:
                break
            net += sol if is_buy else -sol
        return net

    def close_value(self, mint):
        pos = self.positions.get(mint)
        c = self.curves.get(mint)
        if pos is None or c is None or not c["vt"]:
            return 0.0
        tokens = pos[0]
        gross = tokens * c["vq"] / (c["vt"] + tokens) / LAMPORTS
        return gross * (1 - CURVE_FEE) - self.tx_sol

    def entry_score(self, tape, now, rq_sol):
        """None if the launch fails the filter, else a rank score."""
        if tape.created is None or tape.entered:
            return None
        age = now - tape.created
        if age < MIN_AGE or age > MAX_AGE:
            return None
        if rq_sol < MIN_RQ_SOL or rq_sol > MAX_RQ_SOL:
            return None
        if tape.dev_sold or tape.dev_buy > MAX_DEV_BUY_SOL:
            return None
        if not MIN_BUYERS <= len(tape.buyers) <= MAX_BUYERS:
            return None
        if tape.buy_sol <= 0:
            return None
        sell_ratio = tape.sell_sol / tape.buy_sol
        if sell_ratio > MAX_SELL_RATIO:
            return None
        net = tape.buy_sol - tape.sell_sol
        if net < MIN_NET_FLOW_SOL:
            return None
        # Prefer strong net flow, many distinct buyers, little sold back,
        # and reserves in the middle of the band; prefer younger launches.
        mid = (MIN_RQ_SOL + MAX_RQ_SOL) / 2.0
        return (net + 0.5 * len(tape.buyers) - 3.0 * sell_ratio
                - 0.02 * abs(rq_sol - mid) - 0.05 * age)

    def on_batch(self, batch):
        now = batch["slot"]
        elapsed = now - (self.first_slot if self.first_slot is not None else now)
        flatten = elapsed >= FLATTEN_AFTER
        traded, dev_sold_now, whale_sold_now = self.apply_batch(batch)
        orders = []
        cap = self.caps["max_orders_per_batch"]
        pending_mints = {}
        sell_pending = set()
        for side, mint, _q in self.pending.values():
            pending_mints[mint] = pending_mints.get(mint, 0) + 1
            if side == "sell":
                sell_pending.add(mint)

        def send(order, quote_sol=0.0):
            cid = "o%d" % self.next_id
            self.next_id += 1
            amount_key = ("quote_lamports" if order["side"] == "buy"
                          else "token_amount")
            order = {"side": order["side"], "client_id": cid,
                     "mint": order["mint"], amount_key: order[amount_key],
                     "max_slippage_bps": order["max_slippage_bps"]}
            orders.append(order)
            self.pending[cid] = (order["side"], order["mint"], quote_sol)
            pending_mints[order["mint"]] = pending_mints.get(order["mint"], 0) + 1
            if order["side"] == "sell":
                sell_pending.add(order["mint"])

        # 1) Main exits.
        for mint in list(self.held):
            h = self.held[mint]
            pos = self.positions.get(mint)
            if pos is None:
                if mint not in pending_mints:
                    del self.held[mint]
                continue
            h.filled = True
            c = self.curves.get(mint)
            if c is None or c["complete"]:
                continue
            value = self.close_value(mint)
            cost = pos[1]
            ratio = value / cost if cost > 0 else 0.0
            if ratio > h.peak_ratio:
                h.peak_ratio = ratio
            exit_now = h.exiting or flatten
            if not exit_now and value >= cost * (1 + TAKE_PROFIT):
                exit_now = True
            if (not exit_now and h.peak_ratio >= 1 + TRAIL_ARM
                    and ratio <= h.peak_ratio * TRAIL_DROP):
                exit_now = True
            if not exit_now and value <= cost * (1 - STOP_LOSS):
                exit_now = True
            if not exit_now and mint in dev_sold_now:
                exit_now = True
            if not exit_now and mint in whale_sold_now:
                exit_now = True
            if (not exit_now
                    and self.flow(self.tape(mint), now, FADE_WINDOW)
                    < -FADE_NET_SOL):
                exit_now = True
            if not exit_now and now - h.opened >= MAX_HOLD:
                exit_now = True
            if not exit_now:
                continue
            if not h.exiting:
                # First exit decision settles the loss-streak bookkeeping.
                self.loss_streak = self.loss_streak + 1 if value < cost else 0
            h.exiting = True
            if mint in sell_pending or len(orders) >= cap:
                continue
            send({"side": "sell", "mint": mint, "token_amount": str(pos[0]),
                  "max_slippage_bps": 10_000})

        # 2) Probe exits: sell as soon as the probe fill is visible.
        for mint in list(self.probe_open):
            pos = self.positions.get(mint)
            if pos is None:
                if mint not in pending_mints:
                    self.probe_open.discard(mint)
                continue
            c = self.curves.get(mint)
            if c is None or c["complete"] or mint in pending_mints:
                continue
            if len(orders) >= cap:
                break
            send({"side": "sell", "mint": mint, "token_amount": str(pos[0]),
                  "max_slippage_bps": 10_000})

        if flatten or elapsed >= STOP_ENTRIES_AFTER:
            return orders

        # 3) Launch entries, best-scored first.
        free = self.free_cash()
        slots_left = self.caps["max_open_positions"] - self.committed()
        main_left = MAX_MAIN - len(self.held)
        exposure = 0.0
        for mint, h in self.held.items():
            cost = self.positions.get(mint, (0, 0.0))[1]
            exposure += max(h.invested, cost)
        stake = min(STAKE_SOL, STAKE_CASH_FRAC * self.start_cash)
        if self.loss_streak >= 2:
            stake *= LOSS_SHRINK
        cands = []
        for mint in traded:
            if mint in pending_mints or mint in self.probe_open \
                    or mint in self.held or mint in self.positions:
                continue
            c = self.curves.get(mint)
            if c is None or c["complete"] or not c["vt"]:
                continue
            score = self.entry_score(self.tapes[mint], now,
                                     c["rq"] / LAMPORTS)
            if score is not None:
                cands.append((-score, mint))
        cands.sort()
        for _neg, mint in cands:
            if len(orders) >= cap or slots_left <= 0 or main_left <= 0:
                break
            amount = min(self.max_buy_sol(mint), stake,
                         MAX_EXPOSURE_SOL - exposure)
            if amount > free - self.tx_sol:
                amount = free - self.tx_sol
            if amount < MIN_BUY_SOL:
                continue
            lamports = int(amount * LAMPORTS)
            send({"side": "buy", "mint": mint,
                  "quote_lamports": str(lamports),
                  "max_slippage_bps": BUY_SLIP_BPS}, lamports / LAMPORTS)
            self.tapes[mint].entered = True
            self.held[mint] = Held(now, lamports / LAMPORTS)
            free -= lamports / LAMPORTS + self.tx_sol
            exposure += lamports / LAMPORTS
            slots_left -= 1
            main_left -= 1

        # 4) Guardrail pacing probe: one at a time, only when behind pace.
        if (not self.probe_open and slots_left > 0 and len(orders) < cap
                and self.first_time is not None
                and self.last_time is not None):
            pace = min(1.0, (self.last_time - self.first_time) / PACE_SECS)
            in_flight = {m for m in list(self.held) + list(self.probe_open)
                         if m not in self.round_trips}
            have = len(self.round_trips) + len(in_flight)
            if have < TARGET_COINS * pace:
                min_rq = (PROBE_SOL * 10_000
                          / self.caps["max_order_bps_of_real_reserve"])
                probes = []
                for mint in traded:
                    if mint in self.held or mint in self.probe_used \
                            or mint in pending_mints \
                            or mint in self.round_trips \
                            or mint in self.positions:
                        continue
                    c = self.curves.get(mint)
                    if c is None or c["complete"]:
                        continue
                    t = self.tapes[mint]
                    if t.dev_sold:
                        continue
                    if c["rq"] / LAMPORTS < min_rq * PROBE_MIN_RQ_MULT:
                        continue
                    probes.append((-c["rq"], mint))
                probes.sort()
                if probes and free >= PROBE_SOL + 2 * self.tx_sol:
                    mint = probes[0][1]
                    lamports = int(PROBE_SOL * LAMPORTS)
                    send({"side": "buy", "mint": mint,
                          "quote_lamports": str(lamports),
                          "max_slippage_bps": BUY_SLIP_BPS}, PROBE_SOL)
                    self.probe_open.add(mint)
                    self.probe_used.add(mint)
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot is not None else []
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
