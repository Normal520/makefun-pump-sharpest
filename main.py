"""Sharpest paper-sprint bot: selective whale entries, cheap guardrail pacing.

Strategy sketch
---------------
Backtesting on the kit's dev window (four disjoint six-hour slices, plus
overlapping ones) showed broad momentum chasing and young-launch buying lose
steadily after the 1.25%-per-side fees: the median trade is red and the
right tail does not pay for the churn.  One selective signal held up
better: a whale buy (>= 2.5 SOL) into a coin a crowd is already buying with
little selling.  Those get real size (the harness cap, 1% of real
reserves, up to a ceiling) and room to run under a wide trailing stop,
because their payoff is a rare violent continuation.

Everything else is guardrail pacing.  The bot needs round trips on at least
20 coins, so if completed round trips fall behind pace it takes small,
strictly filtered momentum trades (tiny stake, fast exit) and relaxes the
filters in steps only as the deadline pressure grows.  That keeps the cost
of qualifying near zero in the dev slices while the selective signals carry
the PnL variance.  Near the end of a six-hour window it stops opening
normal positions and flattens what it holds.

Deterministic: no clock, no environment, no randomness; ties break on mint.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters ---
WINDOW_SLOTS = 500          # ~110 s of flow at ~4.7 slots/s
# whale follow
WHALE_MIN_SOL = 2.5
WHALE_MIN_REAL = 4.0
WHALE_MAX_REAL = 25.0
WHALE_MIN_BUYERS = 6
WHALE_MAX_SELL_RATIO = 0.20
WHALE_STAKE_CEILING = 0.35
# momentum filters (guardrail-pacing levels reuse these names)
MIN_AGE_SLOTS = 300
MIN_REAL_SOL = 2.5
MAX_REAL_SOL = 20.0
MIN_BUYS = 7
MIN_BUYERS = 5
MIN_NET_SOL = 0.6
MAX_SELL_RATIO = 0.15
MAX_SINGLE_SHARE = 0.8
MIN_LIFT = 0.06
MAX_LIFT = 0.6
MAX_OFF_PEAK = 0.06
STAKE_CEILING_SOL = 0.55
MIN_STAKE_SOL = 0.012
MAX_BUYS_PER_BATCH = 3
MAX_ENTRIES_PER_MINT = 3
REENTRY_COOLDOWN_SEC = 600
BUY_SLIPPAGE_BPS = 2500
SELL_SLIPPAGE_BPS = 4000

# --- exits: kind -> (take_profit, trail_arm, trail_giveback, hard_stop,
#                    stall_sec, stall_mult, max_hold_sec) ---
EXITS = {
    "whale":    (4.00, 1.25, 0.80, 0.82, 240, 1.00, 1500),
    "fallback": (1.08, 1.04, 0.96, 0.96, 90, 1.00, 240),
}
TAKE_PROFIT = 1.35
TRAIL_ARM = 1.10
TRAIL_GIVEBACK = 0.94
HARD_STOP = 0.94
STALL_SEC = 300
STALL_MULT = 1.01
MAX_HOLD_SEC = 900

# --- guardrail pacing / late window (seconds since first event) ---
LATE_NO_BUY_SEC = 5.55 * 3600
LATE_SMALL_SEC = 5.2 * 3600
ROUND_TRIP_TARGET = 21      # guardrail is 20 distinct coins; keep one spare


class MintFlow:
    """Rolling per-coin trade flow over the entry window."""

    __slots__ = ("first_slot", "creator", "trades", "prices",
                 "buyers_all", "creator_sold", "last_buy_sol", "seen_create")

    def __init__(self, slot):
        self.first_slot = slot
        self.creator = None
        self.trades = deque()   # (slot, is_buy, sol, user)
        self.prices = deque()   # (slot, price)
        self.buyers_all = set()
        self.creator_sold = False
        self.last_buy_sol = 0.0
        self.seen_create = False


class Position:
    __slots__ = ("entry_slot", "entry_sec", "peak_mult", "level",
                 "bought_lamports", "kind")

    def __init__(self, slot, sec, level, bought, kind="fallback"):
        self.entry_slot = slot
        self.entry_sec = sec
        self.peak_mult = 0.0
        self.level = level
        self.bought_lamports = bought
        self.kind = kind


flows = {}              # mint -> MintFlow
positions = {}          # mint -> Position (filled buys we still hold)
pending_buys = {}       # mint -> (level, stake_lamports)
pending_sells = set()   # mints with a sell in flight
traded = {}             # mint -> entries taken
last_exit_sec = {}      # mint -> when we last sold it
round_trips = set()     # mints with a completed >=0.01 SOL round trip
first_slot = None
first_sec = None
now_sec = 0.0


def _event_sec(e):
    ts = e.get("block_time") or e.get("timestamp")
    try:
        return float(ts)
    except (TypeError, ValueError):
        return None


def _price(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def _ingest(state, batch):
    global first_slot, first_sec, now_sec
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    for e in batch["events"]:
        sec = _event_sec(e)
        if sec is not None:
            if first_sec is None:
                first_sec = sec
            now_sec = max(now_sec, sec - first_sec)
        mint = e["mint"]
        flow = flows.get(mint)
        if flow is None:
            flow = flows[mint] = MintFlow(e.get("slot", slot))
        if e["event"] == "CreateEvent":
            flow.creator = e.get("creator") or e.get("user")
            flow.seen_create = True
            flow.first_slot = e.get("slot", slot)
        elif e["event"] == "TradeEvent":
            sol = int(e.get("sol_amount") or e.get("quote_amount") or 0) / SOL
            flow.trades.append((e.get("slot", slot), bool(e["is_buy"]), sol, e.get("user")))
            if e["is_buy"]:
                flow.last_buy_sol = sol
                if e.get("user"):
                    flow.buyers_all.add(e["user"])
            elif flow.creator and e.get("user") == flow.creator:
                flow.creator_sold = True
            p = _price(state.curves.get(mint))
            if p:
                flow.prices.append((e.get("slot", slot), p))
        # prune to a little beyond the entry window
        cutoff = slot - WINDOW_SLOTS - 50
        while flow.trades and flow.trades[0][0] < cutoff:
            flow.trades.popleft()
        while flow.prices and flow.prices[0][0] < cutoff:
            flow.prices.popleft()
    if first_sec is None:
        now_sec = max(now_sec, (slot - first_slot) / 4.5)


def _ingest_fills(batch):
    for f in batch["fills"]:
        mint = f["mint"]
        if f["side"] == "buy":
            level, _stake, kind = pending_buys.pop(mint, (0, 0, "fallback"))
            if f["status"] == "filled":
                positions[mint] = Position(
                    batch["slot"], now_sec, level,
                    int(f.get("quote_lamports") or 0), kind)
                traded[mint] = traded.get(mint, 0) + 1
        else:
            pending_sells.discard(mint)
            if f["status"] == "filled":
                pos = positions.pop(mint, None)
                bought = pos.bought_lamports if pos else 0
                if bought >= SOL // 100:
                    round_trips.add(mint)
                last_exit_sec[mint] = now_sec


def _relax_level():
    """0 = normal filters; 1..3 = guardrail-pacing relaxations."""
    # The guardrail counts distinct coins, so count distinct mints here too:
    # a re-entry (up to MAX_ENTRIES_PER_MINT per mint) into a coin that
    # already completed a round trip must not inflate the pace estimate and
    # delay the pacing relaxations past the point where they are needed.
    done = len(round_trips | positions.keys() | pending_buys.keys())
    if done >= ROUND_TRIP_TARGET:
        return 0
    if now_sec > 5.0 * 3600 and done < 21:
        return 3
    if now_sec > 4.0 * 3600 and done < 17:
        return 2
    if now_sec > 2.5 * 3600 and done < 12:
        return 1
    if now_sec > 3600 and done == 0:
        return 1
    return 0


# level -> (min_buys, min_buyers, min_net, min_lift, max_sell_ratio,
#           min_real, max_real, stake_ceiling, min_stake)
LEVELS = {
    0: (MIN_BUYS, MIN_BUYERS, MIN_NET_SOL, MIN_LIFT, MAX_SELL_RATIO,
        MIN_REAL_SOL, MAX_REAL_SOL, STAKE_CEILING_SOL, MIN_STAKE_SOL),
    1: (7, 6, 0.6, 0.06, 0.25, 2.0, 40.0, 0.03, 0.011),
    2: (5, 4, 0.35, 0.03, 0.40, 1.5, 50.0, 0.02, 0.011),
    3: (3, 2, 0.0, -0.05, 0.80, 1.2, 70.0, 0.015, 0.011),
}


def _flow_stats(flow, slot):
    cutoff = slot - WINDOW_SLOTS
    buys = 0
    buy_vol = sell_vol = largest = 0.0
    buyers = set()
    creator_sold = False
    last_buy = False
    for t_slot, is_buy, sol, user in flow.trades:
        if t_slot < cutoff:
            continue
        last_buy = is_buy
        if is_buy:
            buys += 1
            buy_vol += sol
            largest = max(largest, sol)
            if user:
                buyers.add(user)
        else:
            sell_vol += sol
            if flow.creator and user == flow.creator:
                creator_sold = True
    return buys, buy_vol, sell_vol, largest, buyers, creator_sold, last_buy


def _lift(flow, slot, price):
    cutoff = slot - WINDOW_SLOTS
    base = None
    peak = 0.0
    for p_slot, p in flow.prices:
        if p_slot >= cutoff:
            peak = max(peak, p)
            if base is None:
                base = p
    if base is None or base <= 0:
        return None, peak
    return price / base - 1.0, peak


def _candidate(state, mint, slot, level):
    """Return (score, stake_lamports, kind) if mint passes, else None.

    At level 0 the selective whale-follow signal runs;
    at relaxed levels only the pacing momentum filters run, small and
    fast, to keep the round-trip guardrail pace.
    """
    flow = flows.get(mint)
    curve = state.curves.get(mint)
    if flow is None or curve is None or curve.complete:
        return None
    if mint in positions or mint in pending_buys:
        return None
    if traded.get(mint, 0) >= MAX_ENTRIES_PER_MINT:
        return None
    if now_sec - last_exit_sec.get(mint, -1e18) < REENTRY_COOLDOWN_SEC:
        return None
    real = curve.real_quote_reserves / SOL
    price = _price(curve)
    if not price:
        return None
    buys, buy_vol, sell_vol, largest, buyers, creator_sold, last_buy = \
        _flow_stats(flow, slot)
    net = buy_vol - sell_vol
    sell_ratio = sell_vol / buy_vol if buy_vol > 0 else 9.0
    cap = state.max_buy_lamports(mint)

    def sized(ceiling, min_stake=MIN_STAKE_SOL):
        stake = min(cap, int(ceiling * SOL))
        return stake if stake >= int(min_stake * SOL) else None

    if level > 0:
        (min_buys, min_buyers, min_net, min_lift, max_sell_ratio,
         min_real, max_real, ceiling, min_stake) = LEVELS[level]
        if not (min_real <= real <= max_real):
            return None
        if buys < min_buys or len(buyers) < min_buyers or net < min_net:
            return None
        if sell_ratio > max_sell_ratio:
            return None
        lift, _peak = _lift(flow, slot, price)
        if lift is None or lift < min_lift or lift > MAX_LIFT:
            return None
        stake = sized(ceiling, min_stake)
        if stake is None:
            return None
        return net / max(real, 1.0) + lift, stake, "fallback"

    # 1) whale follow: a big buy into a coin a crowd is already buying
    if (flow.last_buy_sol >= WHALE_MIN_SOL and last_buy
            and WHALE_MIN_REAL <= real <= WHALE_MAX_REAL
            and len(buyers) >= WHALE_MIN_BUYERS
            and sell_ratio <= WHALE_MAX_SELL_RATIO and net > 0):
        stake = sized(WHALE_STAKE_CEILING)
        if stake is not None:
            return 10.0 + flow.last_buy_sol, stake, "whale"

    return None

def _exit_orders(state, batch):
    orders = []
    slot = batch["slot"]
    for mint in sorted(positions):
        if mint in pending_sells:
            continue
        holding = state.positions.get(mint)
        if holding is None or holding.token_amount <= 0:
            continue
        pos = positions[mint]
        curve = state.curves.get(mint)
        price = _price(curve)
        if price is None or holding.cost_lamports <= 0:
            continue
        mult = price * holding.token_amount / holding.cost_lamports
        pos.peak_mult = max(pos.peak_mult, mult)
        held = now_sec - pos.entry_sec
        kind = pos.kind if pos.level == 0 else "fallback"
        tp, arm, giveback, stop, stall, stall_mult, max_hold = EXITS[kind]
        if pos.level >= 3:
            max_hold = min(max_hold, 300)
        if now_sec > LATE_SMALL_SEC:
            max_hold = min(max_hold, 420)
        sell = (
            mult >= tp
            or mult <= stop
            or (pos.peak_mult >= arm and mult <= pos.peak_mult * giveback)
            or held >= max_hold
            or (held >= stall and mult < stall_mult)
            or now_sec >= LATE_NO_BUY_SEC
            or (curve is not None and curve.complete)
        )
        if sell:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            pending_sells.add(mint)
    return orders


def on_batch(state, batch):
    _ingest(state, batch)
    _ingest_fills(batch)
    # drop positions the harness already closed (complete / flatten fills
    # arrive as sell fills, handled above; this covers any residual)
    for mint in list(positions):
        if mint not in state.positions and mint not in pending_sells:
            positions.pop(mint, None)
    orders = _exit_orders(state, batch)
    if now_sec >= LATE_NO_BUY_SEC:
        return orders[: state.hello["caps"]["max_orders_per_batch"]]
    level = _relax_level()
    if now_sec > LATE_SMALL_SEC and level == 0:
        return orders[: state.hello["caps"]["max_orders_per_batch"]]
    caps = state.hello["caps"]
    slots_free = caps["max_open_positions"] - state.committed_position_count()
    if slots_free <= 0:
        return orders
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    touched = []
    seen = set()
    for e in batch["events"]:
        if e["event"] == "TradeEvent" and e["mint"] not in seen:
            seen.add(e["mint"])
            touched.append(e["mint"])
    cands = []
    for mint in touched:
        got = _candidate(state, mint, batch["slot"], level)
        if got:
            cands.append((got[0], mint, got[1], got[2]))
    cands.sort(key=lambda c: (-c[0], c[1]))
    buys = 0
    for _score, mint, stake, kind in cands:
        if buys >= MAX_BUYS_PER_BATCH or slots_free <= 0:
            break
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        if free < stake + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": stake,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        pending_buys[mint] = (level, stake, kind)
        free -= stake + tx
        slots_free -= 1
        buys += 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
