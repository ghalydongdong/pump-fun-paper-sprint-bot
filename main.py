#!/usr/bin/env python3
"""Early-burst sniper paper bot for make.fun's Pump.fun 6H Paper Sprint.

Strategy (deterministic, stdlib only, no clock / no randomness):
- Watch each curve from its CreateEvent. A burst is a short, sharp
  buying wave: within a 240-slot (~96 s) window, at least 12 buys from
  at least 6 distinct wallets, net inflow >= 1.00 SOL, price up >= 8%
  from the window start but not already up > 30%, price near its
  window high, and no single buyer above 60% of buy volume.
- Entry only while the curve is young (<= 600 slots, ~4 min, after
  creation) and its real SOL reserves sit in a sane band.
- Size: one single buy of 0.02 SOL per curve, no pyramid, at most
  5 open positions. Small stakes buy breadth toward the 20-coin
  round-trip guardrail.
- Exit the whole position on: take-profit +20% vs cost, stop-loss
  -10% vs cost, max hold 900 slots (~6 min), fade (net outflow
  over the last 120 slots), or one single sell >= 0.5 SOL.
- One entry per curve, then a 600-slot cooldown after an exit.

The grader runs this as ``python3 -P -s main.py`` with PYTHONHASHSEED=0.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL

# --- entry (window measured in slots; 1 Solana slot ~= 0.4 s) ---
WINDOW_SLOTS = 240           # ~96 s burst lookback
MAX_AGE_SLOTS = 600          # ~4 min after CreateEvent
MIN_BUYS = 12                # buy trades in the window
MIN_BUYERS = 6               # distinct buying wallets in the window
MIN_NET_SOL = 1.00           # net buy SOL over the window
MIN_PRICE_UP_BPS = 800       # +8% vs window-start price
MAX_PRICE_UP_BPS = 3000      # skip curves already up > 30% in-window
NEAR_HIGH_BPS = 8500         # price now >= 85% of window high
MAX_BUYER_SHARE_BPS = 6000   # largest single buyer <= 60% of buy SOL
MIN_RQ_SOL = 5               # real SOL reserves at entry
MAX_RQ_SOL = 60
# --- sizing ---
STAKE_LAMPORTS = 2 * LAMPORTS // 100     # 0.02 SOL, single buy, no pyramid
MIN_BUY_LAMPORTS = LAMPORTS // 200      # 0.005 SOL smallest buy
BUY_SLIP_BPS = 500
SELL_SLIP_BPS = 10000
# --- exits ---
TAKE_PROFIT_BPS = 2000       # +20% vs average cost
STOP_LOSS_BPS = 1000         # -10% vs average cost
MAX_HOLD_SLOTS = 900         # ~6 min
FADE_WINDOW_SLOTS = 120
FADE_NET_SOL = -0.10         # exit on net outflow over fade window
BIG_SELL_SOL = 0.5           # exit on any single sell >= 0.5 SOL
COOLDOWN_SLOTS = 600         # wait after an exit before re-entering


class Tape:
    """Rolling trade tape for one curve (insertion-ordered, deterministic)."""

    __slots__ = ("created_slot", "trades", "entered", "cooldown_until",
                 "cost_lamports", "bought_slot")

    def __init__(self, created_slot):
        self.created_slot = created_slot
        # (slot, is_buy, sol_lamports, user, price_num, price_den)
        self.trades = []
        self.entered = False
        self.cooldown_until = -1
        self.cost_lamports = 0
        self.bought_slot = -1


def _price_ratio(num_a, den_a, num_b, den_b):
    """Return (a/b - 1) in bps as int, or None when undefined."""
    if den_a <= 0 or den_b <= 0 or num_b <= 0:
        return None
    return (num_a * den_b * 10000) // (den_a * num_b) - 10000


def _window_stats(tape, slot, window):
    """Aggregate trades with slot > slot - window. Returns dict or None."""
    start = slot - window
    net = 0
    buys = 0
    buy_sol = 0
    buyers = set()
    buyer_sol = {}
    high_num = 0
    high_den = 1
    first_price = None
    last_price = None
    big_sell = 0
    for (ts, is_buy, sol, user, pn, pd) in tape.trades:
        if ts <= start:
            continue
        if first_price is None:
            first_price = (pn, pd)
        last_price = (pn, pd)
        if pn * high_den > high_num * pd:
            high_num, high_den = pn, pd
        if is_buy:
            net += sol
            buy_sol += sol
            buys += 1
            buyers.add(user)
            buyer_sol[user] = buyer_sol.get(user, 0) + sol
        else:
            net -= sol
            if sol > big_sell:
                big_sell = sol
    if first_price is None:
        return None
    max_share = 0
    if buy_sol > 0:
        max_share = max(buyer_sol.values()) * 10000 // buy_sol
    return {
        "net": net, "buys": buys, "buyers": len(buyers),
        "first_price": first_price, "last_price": last_price,
        "high": (high_num, high_den), "max_share_bps": max_share,
        "big_sell": big_sell,
    }


# --- per-run state (module level; one run per process) ---
tapes = {}          # mint -> Tape, insertion ordered
buy_pending = set()   # mints with a buy order in flight (not yet filled)
sell_pending = set()  # mints with a sell order in flight (not yet filled)


def on_batch(state, batch):
    slot = state.slot
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    slots_open = caps["max_open_positions"] - state.committed_position_count()
    orders = []

    # Settle in-flight orders from this batch's fills BEFORE deciding.
    # A buy counts as entered only once it FILLS (a rejected/failed buy
    # leaves the curve eligible for retry); a sell in flight blocks a
    # second sell of the same position (the position still shows in
    # state.positions until its fill arrives).
    for f in batch["fills"]:
        mint = f["mint"]
        tape = tapes.get(mint)
        if tape is None:
            continue
        if f["side"] == "buy":
            buy_pending.discard(mint)
            if f["status"] == "filled":
                tape.entered = True
                tape.bought_slot = f["slot"]
                tape.cost_lamports = int(f["quote_lamports"])
        else:
            sell_pending.discard(mint)
            if f["status"] == "filled":
                tape.cost_lamports = 0

    # Fold this batch's events into tapes (CreateEvent + TradeEvent).
    # Only mints with a trade in this batch can change signal, so entries
    # are evaluated for those mints alone (keeps the run fast).
    active = []
    seen_active = set()
    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        if kind == "CreateEvent":
            if mint not in tapes:
                tapes[mint] = Tape(e["slot"])
        elif kind == "TradeEvent":
            tape = tapes.get(mint)
            if tape is None:
                tape = tapes[mint] = Tape(e.get("slot", slot))
            vq = int(e["virtual_quote_reserves"])
            vt = int(e["virtual_token_reserves"])
            tape.trades.append(
                (e["slot"], bool(e["is_buy"]), int(e["sol_amount"]),
                 e["user"], vq, vt))
            # keep tape bounded: drop trades older than 2 windows
            cut = slot - 2 * WINDOW_SLOTS
            while tape.trades and tape.trades[0][0] <= cut:
                tape.trades.pop(0)
            if mint not in seen_active:
                seen_active.add(mint)
                active.append(mint)

    # --- exits first (whole-position sells) ---
    for mint, holding in list(state.positions.items()):
        if mint in sell_pending:
            continue
        tape = tapes.get(mint)
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        cost = holding.cost_lamports
        if cost <= 0:
            continue
        vq = curve.virtual_quote_reserves
        vt = curve.virtual_token_reserves
        if vt <= 0:
            continue
        value = holding.token_amount * vq // vt
        sell = False
        if value * 10000 >= cost * (10000 + TAKE_PROFIT_BPS):
            sell = True
        elif value * 10000 < cost * (10000 - STOP_LOSS_BPS):
            sell = True
        elif tape is not None and tape.bought_slot >= 0 and slot - tape.bought_slot > MAX_HOLD_SLOTS:
            sell = True
        if not sell and tape is not None:
            fade = _window_stats(tape, slot, FADE_WINDOW_SLOTS)
            if fade is not None and fade["net"] < int(FADE_NET_SOL * LAMPORTS):
                sell = True
            elif fade is not None and fade["big_sell"] >= int(BIG_SELL_SOL * LAMPORTS):
                sell = True
        if sell:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIP_BPS})
            sell_pending.add(mint)
            if tape is not None:
                tape.cooldown_until = slot + COOLDOWN_SLOTS
                tape.cost_lamports = 0
            if len(orders) >= caps["max_orders_per_batch"]:
                return orders

    # --- entries (only mints active in this batch) ---
    for mint in active:
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        tape = tapes[mint]
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if tape.entered or mint in state.positions:
            continue
        if mint in buy_pending:
            continue
        if slot - tape.created_slot > MAX_AGE_SLOTS:
            continue
        if slot < tape.cooldown_until:
            continue
        rq_sol = curve.real_quote_reserves
        if rq_sol < MIN_RQ_SOL * LAMPORTS or rq_sol > MAX_RQ_SOL * LAMPORTS:
            continue
        stats = _window_stats(tape, slot, WINDOW_SLOTS)
        if stats is None:
            continue
        if stats["net"] < int(MIN_NET_SOL * LAMPORTS):
            continue
        if stats["buys"] < MIN_BUYS or stats["buyers"] < MIN_BUYERS:
            continue
        if stats["max_share_bps"] > MAX_BUYER_SHARE_BPS:
            continue
        up = _price_ratio(stats["last_price"][0], stats["last_price"][1],
                          stats["first_price"][0], stats["first_price"][1])
        if up is None or up < MIN_PRICE_UP_BPS or up > MAX_PRICE_UP_BPS:
            continue
        near = _price_ratio(stats["last_price"][0], stats["last_price"][1],
                            stats["high"][0], stats["high"][1])
        if near is None or near < NEAR_HIGH_BPS - 10000:
            continue
        if slots_open <= 0:
            continue
        amount = min(STAKE_LAMPORTS, state.max_buy_lamports(mint))
        if amount < MIN_BUY_LAMPORTS or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint,
                       "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIP_BPS})
        free -= amount + tx
        slots_open -= 1
        buy_pending.add(mint)
        tape.bought_slot = slot
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
