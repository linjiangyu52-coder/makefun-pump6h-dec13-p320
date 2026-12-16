"""Second-wave dip bot for the pump.fun 6h paper replay.

Most new bonding curves die quietly, and chasing the first vertical move
means providing exit liquidity. This bot waits for the second wave: a curve
that already proved demand (many distinct buyers, deep real reserves, a
real run-up from its first trade), then pulled back 14-38% from its peak
while buy flow is returning in the recent window. It buys that dip small,
and leaves mechanically and fast: tight stop, modest take-profit, a
trailing stop once in profit, and a short time stop so a slot never rots.

Deterministic: no clock, no randomness, iteration only over insertion
ordered dicts and sorted candidate lists. Speaks agent-fun/replay/v2
directly on stdin/stdout; no dependencies.
"""

import json
import sys

LAMPORTS = 1_000_000_000

# Entry filters
MIN_BUYERS = 25            # distinct buyers seen before we consider a coin
MIN_REAL_SOL = 15.0        # real reserves (SOL) floor: proven demand
MAX_REAL_SOL = 65.0       # above this the easy part of the curve is gone
MAX_AGE_SLOTS = 2400       # only young coins (~6 min at 2.5 slots/s)
MIN_BUY_SHARE = 0.65      # buy SOL / (buy+sell SOL)
MAX_RUNUP = 7.0           # price vs first trade price ceiling
MIN_RUNUP = 1.8          # some confirmation, not a flatline
RECENT_SLOTS = 150        # recent-flow window
MIN_RECENT_BUYERS = 5

# Sizing / exits
BASE_STAKE = int(0.03 * LAMPORTS)
MAX_STAKE = int(0.12 * LAMPORTS)
MIN_STAKE = int(0.02 * LAMPORTS)
STOP_LOSS = -0.06
TAKE_PROFIT = 0.25
TRAIL_ARM = 0.08          # arm trailing stop after +22%
TRAIL_GAP = 0.06          # exit if price falls 13% below peak
MAX_HOLD_SLOTS = 700     # ~17 min, then free the slot
SLIPPAGE_BPS = 2500


class Coin:
    __slots__ = ("mint", "created_slot", "buyers", "sellers", "buy_sol",
                 "sell_sol", "first_price", "price", "peak_price",
                 "real_sol", "complete", "recent", "creator", "creator_buy")

    def __init__(self, mint, slot):
        self.mint = mint
        self.created_slot = slot
        self.buyers = set()
        self.sellers = set()
        self.buy_sol = 0.0
        self.sell_sol = 0.0
        self.first_price = None
        self.price = None
        self.peak_price = None
        self.real_sol = 0.0
        self.complete = False
        self.recent = []          # (slot, user, is_buy, sol)
        self.creator = None
        self.creator_buy = 0.0


class Bot:
    def __init__(self, hello):
        self.caps = hello["caps"]
        fees = hello["fees"]
        self.tx_fee = int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])
        self.cash = int(hello["capital"]["lamports"])
        self.coins = {}           # mint -> Coin, insertion ordered
        self.positions = {}       # mint -> {tokens, cost, entry_price, peak, since}
        self.pending_buys = {}    # client_id -> mint
        self.pending_sells = set()
        self.traded = set()       # mints we have ever bought (one shot each)
        self.seq_orders = 0
        self.slot = 0

    # -- state updates -------------------------------------------------
    def coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot)
            self.coins[mint] = c
        return c

    def apply(self, batch):
        self.slot = batch["slot"]
        for f in batch["fills"]:
            cid = f.get("client_id")
            self.pending_buys.pop(cid, None)
            self.pending_sells.discard(cid)
        account = batch["account"]
        self.cash = int(account["cash_lamports"])
        held = {}
        for p in account["positions"]:
            tokens = int(p["token_amount"])
            if tokens > 0:
                held[p["mint"]] = (tokens, int(p["cost_lamports"]))
        for mint in list(self.positions):
            if mint not in held:
                del self.positions[mint]
        for mint, (tokens, cost) in held.items():
            pos = self.positions.get(mint)
            if pos is None:
                c = self.coins.get(mint)
                price = c.price if c and c.price else 0.0
                self.positions[mint] = {"tokens": tokens, "cost": cost,
                                        "entry_price": price, "peak": price,
                                        "since": self.slot}
            else:
                pos["tokens"] = tokens
                pos["cost"] = cost
        for m in batch["marks"]:
            c = self.coin(m["mint"], m["slot"])
            self._reserves(c, m)
        for e in batch["events"]:
            kind = e["event"]
            c = self.coin(e["mint"], e["slot"])
            if kind == "CreateEvent":
                c.created_slot = e["slot"]
                c.creator = e.get("creator") or e.get("user")
                self._reserves(c, e)
            elif kind == "TradeEvent":
                self._reserves(c, e)
                sol = int(e.get("sol_amount") or 0) / LAMPORTS
                user = e.get("user")
                if e.get("is_buy"):
                    c.buyers.add(user)
                    c.buy_sol += sol
                    if user is not None and user == c.creator:
                        c.creator_buy += sol
                else:
                    c.sellers.add(user)
                    c.sell_sol += sol
                c.recent.append((e["slot"], user, bool(e.get("is_buy")), sol))
                if len(c.recent) > 400:
                    c.recent = c.recent[-300:]
            else:
                c.complete = True

    def _reserves(self, c, e):
        vt = int(e.get("virtual_token_reserves") or 0)
        vq = int(e.get("virtual_quote_reserves") or e.get("virtual_sol_reserves") or 0)
        rq = int(e.get("real_quote_reserves") or e.get("real_sol_reserves") or 0)
        if vt > 0 and vq > 0:
            c.price = vq / vt
            if c.first_price is None:
                c.first_price = c.price
            if c.peak_price is None or c.price > c.peak_price:
                c.peak_price = c.price
        c.real_sol = rq / LAMPORTS

    # -- decisions -----------------------------------------------------
    def score(self, c):
        """Return a stake in lamports if the coin qualifies, else 0."""
        if c.complete or c.price is None or c.first_price is None:
            return 0
        age = self.slot - c.created_slot
        if age < 0 or age > MAX_AGE_SLOTS:
            return 0
        if len(c.buyers) < MIN_BUYERS:
            return 0
        if not (MIN_REAL_SOL <= c.real_sol <= MAX_REAL_SOL):
            return 0
        total = c.buy_sol + c.sell_sol
        if total <= 0 or c.buy_sol / total < MIN_BUY_SHARE:
            return 0
        runup = c.price / c.first_price
        if runup < MIN_RUNUP or runup > MAX_RUNUP:
            return 0
        if not c.peak_price or not (0.62 * c.peak_price <= c.price <= 0.86 * c.peak_price):
            return 0  # dip entry: proven curve, pulled back, not collapsed
        cutoff = self.slot - RECENT_SLOTS
        recent_buyers = {u for (s, u, b, _sol) in c.recent if b and s >= cutoff}
        if len(recent_buyers) < MIN_RECENT_BUYERS:
            return 0
        recent_net = sum(sol if b else -sol for (s, _u, b, sol) in c.recent if s >= cutoff)
        if recent_net <= 0:
            return 0  # flow must be returning, not still leaving
        # Breadth and depth scale the stake; creator-heavy flow shrinks it.
        strength = min(1.0, (len(c.buyers) - MIN_BUYERS) / 18.0)
        depth = min(1.0, c.real_sol / 35.0)
        stake = BASE_STAKE + int((MAX_STAKE - BASE_STAKE) * (0.6 * strength + 0.4 * depth))
        if c.buy_sol > 0 and c.creator_buy / c.buy_sol > 0.45:
            stake //= 2
        return stake

    def exits(self, orders):
        for mint in sorted(self.positions):
            pos = self.positions[mint]
            c = self.coins.get(mint)
            if c is None or c.complete or c.price is None:
                continue
            if pos["entry_price"] <= 0:
                pos["entry_price"] = c.price
                pos["peak"] = c.price
                continue
            if c.price > pos["peak"]:
                pos["peak"] = c.price
            gain = c.price / pos["entry_price"] - 1.0
            peak_gain = pos["peak"] / pos["entry_price"] - 1.0
            reason = (
                gain <= STOP_LOSS
                or gain >= TAKE_PROFIT
                or (peak_gain >= TRAIL_ARM and c.price <= pos["peak"] * (1 - TRAIL_GAP))
                or self.slot - pos["since"] >= MAX_HOLD_SLOTS
            )
            if reason and mint not in self.pending_sells:
                cid = self._cid()
                self.pending_sells.add(mint)
                orders.append({"side": "sell", "client_id": cid, "mint": mint,
                               "token_amount": str(pos["tokens"]),
                               "max_slippage_bps": SLIPPAGE_BPS})

    def entries(self, orders):
        committed = len(self.positions) + len(set(self.pending_buys.values()))
        slots = self.caps["max_open_positions"] - committed
        if slots <= 0:
            return
        free = self.cash - sum(1 for _ in self.pending_buys) * self.tx_fee
        cands = []
        for mint, c in self.coins.items():
            if mint in self.traded or mint in self.positions:
                continue
            stake = self.score(c)
            if stake > 0:
                cands.append((-len(c.buyers), -c.real_sol, mint, stake))
        cands.sort()
        for _b, _r, mint, stake in cands:
            if slots <= 0 or len(orders) >= self.caps["max_orders_per_batch"]:
                break
            c = self.coins[mint]
            cap = int(c.real_sol * LAMPORTS) * self.caps["max_order_bps_of_real_reserve"] // 10_000
            amount = min(stake, cap)
            if amount < MIN_STAKE or free < amount + self.tx_fee:
                continue
            cid = self._cid()
            self.pending_buys[cid] = mint
            self.traded.add(mint)
            orders.append({"side": "buy", "client_id": cid, "mint": mint,
                           "quote_lamports": str(amount),
                           "max_slippage_bps": SLIPPAGE_BPS})
            free -= amount + self.tx_fee
            slots -= 1

    def _cid(self):
        self.seq_orders += 1
        return "o%d" % self.seq_orders

    def on_batch(self, batch):
        self.apply(batch)
        orders = []
        self.exits(orders)
        self.entries(orders)
        return orders[: self.caps["max_orders_per_batch"]]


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
            orders = bot.on_batch(msg) if bot else []
            out.write(json.dumps({"type": "reply", "seq": msg["seq"], "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
