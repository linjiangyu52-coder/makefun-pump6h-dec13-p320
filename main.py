"""Pump.fun paper-replay bot (agent-fun/replay/v2), standalone stdlib only.

Strategy: wait for a young bonding curve to prove broad demand (many distinct
buyers, mostly buy flow, real reserves in a mid range, price already run up
several-fold from creation), then buy the pullback from its peak rather than
chasing the top, provided buyers are still active in the last 150 slots.
Position size scales with buyer breadth and reserve depth, and is halved when
the creator dominates buy flow. Exits: -6% stop, +25% take-profit, trailing
stop once up 8% (sell on a 6% drop from the position peak), or 700 slots held.
Fully deterministic: no clock, no randomness, explicit sort orders everywhere.

Entry filters (all must hold): age 0..2400 slots, >=25 distinct buyers, real
reserves 15..65 SOL, buy share of flow >=65%, price 1.8x..7x its creation
price and pulled back to 62%..86% of the peak, and >=5 distinct buyers with
net positive flow in the last 150 slots. Stake is 0.03..0.12 SOL scaled by
buyer breadth (60%) and reserve depth (40%), capped by the per-order reserve
bps limit, skipped under 0.02 SOL; one buy per coin, ever.
"""

import json
import sys
from collections import deque

LAMPORTS_PER_SOL = 1_000_000_000
BUY_SLIPPAGE_BPS = 1500
SELL_SLIPPAGE_BPS = 2500
MIN_BUY_LAMPORTS = 20_000_000  # 0.02 SOL


def as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Coin:
    __slots__ = (
        "mint", "created_slot", "creator", "buyers", "sellers",
        "buy_sol", "sell_sol", "creator_buy", "first_price", "price",
        "peak_price", "real_quote_reserves", "complete", "recent",
    )

    def __init__(self, mint):
        self.mint = mint
        self.created_slot = None
        self.creator = None
        self.buyers = set()
        self.sellers = set()
        self.buy_sol = 0.0
        self.sell_sol = 0.0
        self.creator_buy = 0.0
        self.first_price = None
        self.price = None
        self.peak_price = None
        self.real_quote_reserves = 0
        self.complete = False
        # (slot, user, is_buy, sol), pruned to the trailing 150 slots on
        # every trade so a long replay cannot grow it without bound.
        self.recent = deque()

    def update_reserves(self, msg):
        vt = as_int(msg.get("virtual_token_reserves"))
        vq = as_int(msg.get("virtual_quote_reserves"))
        if vt > 0 and vq > 0:
            self.price = vq / vt
            if self.first_price is None:
                self.first_price = self.price
            if self.peak_price is None or self.price > self.peak_price:
                self.peak_price = self.price
        if "real_quote_reserves" in msg:
            self.real_quote_reserves = as_int(msg.get("real_quote_reserves"))

    @property
    def real_sol(self):
        return self.real_quote_reserves / LAMPORTS_PER_SOL


class Bot:
    def __init__(self):
        self.caps = {}
        self.tx_fee = 0
        self.coins = {}
        self.bought = set()
        self.pending = {}       # client_id -> (side, mint, quote_lamports)
        self.pending_sell = set()
        self.next_id = 1
        # mint -> [entry_price, position_peak, entry_slot]
        self.held = {}

    def coin(self, mint):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint)
            self.coins[mint] = c
        return c

    def on_hello(self, msg):
        self.caps = msg.get("caps") or {}
        fees = msg.get("fees") or {}
        self.tx_fee = as_int(fees.get("base_fee_lamports")) + as_int(
            fees.get("priority_fee_lamports"))

    def apply_event(self, e):
        mint = e.get("mint")
        if not mint:
            return
        kind = e.get("event") or e.get("type")
        c = self.coin(mint)
        slot = as_int(e.get("slot"))
        if kind == "CreateEvent":
            c.created_slot = slot
            c.creator = e.get("creator")
            c.update_reserves(e)
            # A fresh curve holds no real quote yet, whatever the field says.
            c.real_quote_reserves = 0
            if c.price is not None:
                c.first_price = c.price
                c.peak_price = c.price
        elif kind == "TradeEvent":
            c.update_reserves(e)
            user = e.get("user")
            sol = as_int(e.get("sol_amount")) / LAMPORTS_PER_SOL
            is_buy = bool(e.get("is_buy"))
            if is_buy:
                c.buyers.add(user)
                c.buy_sol += sol
                if user is not None and user == c.creator:
                    c.creator_buy += sol
            else:
                c.sellers.add(user)
                c.sell_sol += sol
            c.recent.append((slot, user, is_buy, sol))
            # Trades arrive in slot order, so anything older than this
            # trade's 150-slot window can never count as "recent" again.
            cutoff = slot - 150
            while c.recent and c.recent[0][0] < cutoff:
                c.recent.popleft()
        elif kind == "CompleteEvent":
            c.complete = True

    def entry_candidate(self, c, slot):
        """Return stake in lamports if the coin passes every entry filter."""
        if c.complete or c.created_slot is None or c.mint in self.bought:
            return None
        age = slot - c.created_slot
        if age < 0 or age > 2400:
            return None
        buyers = len(c.buyers)
        if buyers < 25:
            return None
        real_sol = c.real_sol
        if real_sol < 15.0 or real_sol > 65.0:
            return None
        total = c.buy_sol + c.sell_sol
        if total <= 0 or c.buy_sol / total < 0.65:
            return None
        if not c.price or not c.first_price or not c.peak_price:
            return None
        runup = c.price / c.first_price
        if runup < 1.8 or runup > 7.0:
            return None
        if c.price < 0.62 * c.peak_price or c.price > 0.86 * c.peak_price:
            return None
        cutoff = slot - 150
        recent_buyers = set()
        net = 0.0
        for rslot, user, is_buy, sol in c.recent:
            if rslot < cutoff:
                continue
            if is_buy:
                recent_buyers.add(user)
                net += sol
            else:
                net -= sol
        if len(recent_buyers) < 5 or net <= 0:
            return None
        strength = (0.6 * min(1.0, (buyers - 25) / 18.0)
                    + 0.4 * min(1.0, real_sol / 35.0))
        stake_sol = 0.03 + (0.12 - 0.03) * strength
        if c.buy_sol > 0 and c.creator_buy / c.buy_sol > 0.45:
            stake_sol *= 0.5
        stake = int(stake_sol * LAMPORTS_PER_SOL)
        cap = (c.real_quote_reserves
               * as_int(self.caps.get("max_order_bps_of_real_reserve")) // 10000)
        amount = min(stake, cap)
        if amount < MIN_BUY_LAMPORTS:
            return None
        return amount

    def on_batch(self, msg):
        slot = as_int(msg.get("slot"))
        for f in msg.get("fills") or []:
            gone = self.pending.pop(f.get("client_id"), None)
            if gone and gone[0] == "sell":
                self.pending_sell.discard(gone[1])
        account = msg.get("account") or {}
        cash = as_int(account.get("cash_lamports"))
        positions = {}
        for p in account.get("positions") or []:
            tokens = as_int(p.get("token_amount"))
            if tokens > 0:
                positions[p.get("mint")] = tokens
        for m in msg.get("marks") or []:
            if m.get("mint"):
                self.coin(m["mint"]).update_reserves(m)
        for e in msg.get("events") or []:
            self.apply_event(e)

        # Track entry price / peak / entry slot for held positions.
        for mint in list(self.held):
            if mint not in positions:
                del self.held[mint]
        for mint in sorted(positions):
            c = self.coins.get(mint)
            price = c.price if c else None
            if mint not in self.held:
                if price:
                    self.held[mint] = [price, price, slot]
            elif price and price > self.held[mint][1]:
                self.held[mint][1] = price

        max_orders = as_int(self.caps.get("max_orders_per_batch"), 10**9)
        max_open = as_int(self.caps.get("max_open_positions"), 10**9)
        orders = []

        def emit(order):
            order["client_id"] = "o%d" % self.next_id
            self.next_id += 1
            # Wire order: side, client_id, mint, amount, slippage.
            amount_key = ("quote_lamports" if order["side"] == "buy"
                          else "token_amount")
            wire = {"side": order["side"], "client_id": order["client_id"],
                    "mint": order["mint"], amount_key: str(order[amount_key]),
                    "max_slippage_bps": order["max_slippage_bps"]}
            orders.append(wire)
            self.pending[wire["client_id"]] = (
                wire["side"], wire["mint"],
                as_int(wire.get("quote_lamports")))
            return wire

        # Exits first, in mint order for determinism.
        for mint in sorted(positions):
            if len(orders) >= max_orders:
                break
            if mint in self.pending_sell or mint not in self.held:
                continue
            c = self.coins.get(mint)
            if c is None or c.complete or not c.price:
                continue
            entry_price, peak, entry_slot = self.held[mint]
            gain = c.price / entry_price - 1.0
            peak_gain = peak / entry_price - 1.0
            should_sell = (
                gain <= -0.06
                or gain >= 0.25
                or (peak_gain >= 0.08 and c.price <= peak * 0.94)
                or slot - entry_slot >= 700
            )
            if should_sell:
                emit({"side": "sell", "mint": mint,
                      "token_amount": positions[mint],
                      "max_slippage_bps": SELL_SLIPPAGE_BPS})
                self.pending_sell.add(mint)

        # Entries, strongest demand first.
        committed = len(set(positions) | {
            mint for side, mint, _ in self.pending.values() if side == "buy"})
        free = cash
        for side, _mint, amount in self.pending.values():
            free -= self.tx_fee
            if side == "buy":
                free -= amount
        candidates = []
        for mint in sorted(self.coins):
            if mint in positions:
                continue
            c = self.coins[mint]
            # Cheap rejects before the full filter: finished curves and
            # coins past the entry age window never become candidates.
            if c.complete or c.mint in self.bought:
                continue
            if c.created_slot is None or slot - c.created_slot > 2400:
                continue
            amount = self.entry_candidate(c, slot)
            if amount is not None:
                candidates.append((-len(c.buyers), -c.real_sol, mint, amount))
        candidates.sort()
        for _neg_buyers, _neg_real, mint, amount in candidates:
            if len(orders) >= max_orders or committed >= max_open:
                break
            if free < amount + self.tx_fee:
                continue
            emit({"side": "buy", "mint": mint, "quote_lamports": amount,
                  "max_slippage_bps": BUY_SLIPPAGE_BPS})
            self.bought.add(mint)
            committed += 1
            free -= amount + self.tx_fee

        return {"type": "reply", "seq": msg.get("seq"), "orders": orders}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            reply = bot.on_batch(msg)
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
