#!/usr/bin/env python3
"""Burst-chasing paper bot for make.fun's Pump.fun 6H Paper Sprint.

The idea: catch a fresh curve while its first buying wave is still
young, then leave quickly at the first sign the wave is fading.

A wave means, over the last 240 slots (about 96 seconds):
- at least 12 buys from at least 6 different wallets;
- net inflow of 1 SOL or more;
- the price up 8% to 30% from the window's open while holding at
  least 85% of the window's peak;
- no single buyer behind more than 60% of the buy volume.
The curve itself must be no older than 600 slots and must hold
between 5 and 60 SOL of real reserves.

One buy per curve, 0.02 SOL, never adding, at most five open
positions. The whole position is sold on a 20% gain, a 10% loss,
900 slots held, a fade (net outflow across 120 slots), or a single
sell of 0.5 SOL or more. After any exit the curve rests 600 slots.

A curve is entered at most once per run: once its buy fills, the
curve is never entered again, even after the rest. (The rest is set
on exit, but with the entered flag never cleared it never unblocks
anything on its own.)

Standard library only. No clock, no randomness, no environment
reads: the same batches always produce the same orders.
"""

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "vendor"))

import makefun_bot  # noqa: E402

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL

# --- sizing ---
STAKE = LAMPORTS // 50       # one 0.02 SOL buy, never adding
MIN_STAKE = LAMPORTS // 200  # smallest buy the bot will place
BUY_SLIP = 500
SELL_SLIP = 10000

# --- exits ---
WIN_BPS = 2000         # sell the whole position at +20% vs cost
LOSE_BPS = 1000        # or at -10% vs cost
HOLD_MAX = 900         # or after ~6 min held
FADE_SPAN = 120        # fade is judged over this many slots
FADE_FLOW_SOL = -0.10  # exit when net flow is worse than this
DUMP_SOL = 0.5         # exit on a single sell this big or bigger
REST_SLOTS = 600       # sit out this long after an exit

# --- what counts as a burst (1 Solana slot is about 0.4 s) ---
LOOKBACK = 240            # burst window, ~96 s
MAX_CURVE_AGE = 600       # enter only within ~4 min of creation
NEED_BUYS = 12            # buys inside the window
NEED_WALLETS = 6          # distinct buyers inside the window
NEED_FLOW_SOL = 1.00      # net buy SOL inside the window
RISE_MIN_BPS = 800        # price up at least 8% across the window
RISE_MAX_BPS = 3000       # skip curves already up over 30%
PEAK_MIN_BPS = 8500       # price must hold 85% of the window peak
TOP_WALLET_MAX_BPS = 6000 # largest single buyer, at most 60% of buy SOL
RESERVE_MIN_SOL = 5       # real SOL reserves at entry
RESERVE_MAX_SOL = 60


class CurveLog:
    """Trade history for one curve, kept in arrival order."""

    __slots__ = ("bought_slot", "cost_lamports", "cooldown_until",
                 "created_slot", "entered", "trades")

    def __init__(self, created_slot):
        self.created_slot = created_slot
        self.trades = []
        self.entered, self.cost_lamports = False, 0
        self.bought_slot, self.cooldown_until = -1, -1


# --- one run's state (module level; a process handles a single run) ---
LOGS = {}                           # mint -> CurveLog, first-seen order
BUYS_OUT, SELLS_OUT = set(), set()  # mints with an order sent, fill pending


def on_batch(state, batch):
    slot = state.slot
    orders = []
    caps = state.hello["caps"]
    limit = caps["max_orders_per_batch"]
    tx = state.tx_fee_lamports()
    cash = state.free_cash_lamports()
    room = caps["max_open_positions"] - state.committed_position_count()
    _settle(batch)
    live = _ingest(batch, slot)
    if _exits(state, slot, orders, limit):
        return orders
    cash, room = _entries(state, slot, orders, live, cash, room, tx, limit)
    return orders


def _settle(batch):
    """Fold this batch's fills into the pending sets and the logs.

    A buy counts as entered only once it fills; a rejected buy leaves
    the curve eligible to try again. A sell in flight blocks a second
    sell of the same position.
    """
    for fill in batch["fills"]:
        log = LOGS.get(fill["mint"])
        if log is None:
            continue
        done = fill["status"] == "filled"
        if fill["side"] == "sell":
            SELLS_OUT.discard(fill["mint"])
            if done:
                log.cost_lamports = 0
        else:
            BUYS_OUT.discard(fill["mint"])
            if done:
                log.entered = True
                log.bought_slot = fill["slot"]
                log.cost_lamports = int(fill["quote_lamports"])


def _ingest(batch, slot):
    """Fold the batch's events into the logs; return mints that traded."""
    prune_before = slot - 2 * LOOKBACK
    live = []
    seen = set()
    for event in batch["events"]:
        mint = event["mint"]
        if event["event"] == "CreateEvent":
            if mint not in LOGS:
                LOGS[mint] = CurveLog(event["slot"])
        elif event["event"] == "TradeEvent":
            log = LOGS.get(mint)
            if log is None:
                log = LOGS[mint] = CurveLog(event.get("slot", slot))
            log.trades.append(
                (event["slot"], bool(event["is_buy"]), int(event["sol_amount"]),
                 event["user"], int(event["virtual_quote_reserves"]),
                 int(event["virtual_token_reserves"])))
            while log.trades and log.trades[0][0] <= prune_before:
                log.trades.pop(0)
            if mint not in seen:
                seen.add(mint)
                live.append(mint)
    return live


def _exits(state, slot, orders, limit):
    """Sell whole positions that hit an exit; True when the batch fills up."""
    for mint, holding in list(state.positions.items()):
        if mint in SELLS_OUT:
            continue
        log = LOGS.get(mint)
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        cost = holding.cost_lamports
        if cost <= 0:
            continue
        quote = curve.virtual_quote_reserves
        tokens = curve.virtual_token_reserves
        if tokens <= 0:
            continue
        worth = holding.token_amount * quote
        value = worth // tokens
        take = value * 10000 >= cost * (10000 + WIN_BPS)
        stop = value * 10000 < cost * (10000 - LOSE_BPS)
        stale = (log is not None and log.bought_slot >= 0
                 and slot - log.bought_slot > HOLD_MAX)
        sell = take or stop or stale
        if not sell and log is not None:
            fade = _window_readout(log, slot, FADE_SPAN)
            if fade is not None:
                if fade["flow"] < int(FADE_FLOW_SOL * LAMPORTS):
                    sell = True
                elif fade["worst_sell"] >= int(DUMP_SOL * LAMPORTS):
                    sell = True
        if not sell:
            continue
        if log is not None:
            log.cooldown_until = slot + REST_SLOTS
            log.cost_lamports = 0
        order = {"side": "sell", "mint": mint,
                 "token_amount": holding.token_amount,
                 "max_slippage_bps": SELL_SLIP}
        orders.append(order)
        SELLS_OUT.add(mint)
        if len(orders) >= limit:
            return True
    return False


def _entries(state, slot, orders, live, cash, room, tx, limit):
    """Buy fresh bursts; returns the updated (cash, room)."""
    for mint in live:
        if len(orders) >= limit:
            break
        log = LOGS[mint]
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if log.entered or mint in state.positions or mint in BUYS_OUT:
            continue
        if slot - log.created_slot > MAX_CURVE_AGE:
            continue
        if slot < log.cooldown_until:
            continue
        reserves = curve.real_quote_reserves
        if reserves < RESERVE_MIN_SOL * LAMPORTS:
            continue
        if reserves > RESERVE_MAX_SOL * LAMPORTS:
            continue
        stats = _window_readout(log, slot, LOOKBACK)
        if stats is None:
            continue
        if stats["flow"] < int(NEED_FLOW_SOL * LAMPORTS):
            continue
        if stats["n_buy"] < NEED_BUYS:
            continue
        if stats["n_wallets"] < NEED_WALLETS:
            continue
        if stats["top_share"] > TOP_WALLET_MAX_BPS:
            continue
        rise = _move_bps(stats["last_px"][0], stats["last_px"][1],
                         stats["open_px"][0], stats["open_px"][1])
        if rise is None:
            continue
        if not RISE_MIN_BPS <= rise <= RISE_MAX_BPS:
            continue
        near = _move_bps(stats["last_px"][0], stats["last_px"][1],
                         stats["peak"][0], stats["peak"][1])
        if near is None:
            continue
        if near + 10000 < PEAK_MIN_BPS:
            continue
        if room <= 0:
            continue
        size = min(STAKE, state.max_buy_lamports(mint))
        if size < MIN_STAKE:
            continue
        if cash < size + tx:
            continue
        log.bought_slot = slot
        order = {"side": "buy", "mint": mint,
                 "quote_lamports": size,
                 "max_slippage_bps": BUY_SLIP}
        orders.append(order)
        BUYS_OUT.add(mint)
        cash -= size + tx
        room -= 1
    return cash, room


def _move_bps(top_num, top_den, base_num, base_den):
    """(top / base - 1) in basis points; None when it cannot be formed."""
    if top_den <= 0 or base_den <= 0 or base_num <= 0:
        return None
    scaled = top_num * base_den * 10000
    return scaled // (top_den * base_num) - 10000


def _window_readout(log, slot, span):
    """Summarise the log's trades newer than slot - span; None if none."""
    floor = slot - span
    fresh = [t for t in log.trades if t[0] > floor]
    if not fresh:
        return None
    flow = 0
    n_buys = 0
    buy_flow = 0
    wallets = set()
    per_wallet = {}
    peak_num = 0
    peak_den = 1
    worst_sell = 0
    for when, buying, amount, who, num, den in fresh:
        if num * peak_den > peak_num * den:
            peak_num, peak_den = num, den
        if buying:
            flow += amount
            buy_flow += amount
            n_buys += 1
            wallets.add(who)
            per_wallet[who] = per_wallet.get(who, 0) + amount
        else:
            flow -= amount
            if amount > worst_sell:
                worst_sell = amount
    top = 0
    if buy_flow > 0:
        top = max(per_wallet.values()) * 10000 // buy_flow
    first = fresh[0]
    last = fresh[-1]
    return {
        "flow": flow,
        "n_buy": n_buys,
        "n_wallets": len(wallets),
        "open_px": (first[4], first[5]),
        "last_px": (last[4], last[5]),
        "peak": (peak_num, peak_den),
        "top_share": top,
        "worst_sell": worst_sell,
    }


if __name__ == "__main__":
    makefun_bot.run(on_batch)
