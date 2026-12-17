"""Pump Sprint Dec 17: deterministic paper-trading bot for make.fun replay.

Ranked by net PnL over a forward 6-hour pump.fun window (10 SOL paper,
at most 5 open positions, 1%-of-reserve order cap), with a breadth
guardrail: at least 20 distinct coins must complete a round trip of
0.01 SOL or more, and drawdown must stay under 50%.

The one lever this iteration changes versus a plain momentum rotation is
a volatility-regime filter on entry. Momentum rotation churns: it buys
the vertical print, gets whipsawed by the next two batches, stops out,
and pays the round-trip fees again on the next coin. So a coin here has
to prove traction *and* a tradeable regime before the main lane touches
it:

* liquidity: 25+ SOL of real quote reserves and 40+ trades, so the
  ticket is small against the curve and the exit is real;
* flow: buy volume beating sell volume by 1.5x, at least 22 buys;
* trend: price 1.3x-3.0x its first print and within 12% of its peak
  (momentum alive, not a corpse bounce, not already parabolic);
* regime: the last handful of observed price steps must be orderly --
  mean absolute step at most 7%, no single step above 20%, and the most
  recent step not a vertical chase print above 12%. A coin that only
  moves in 30% jumps is a coin whose stop-loss is a coin flip.

Sizing is deliberately strict: 0.25-0.45 SOL scaled by reserves, never
above the harness cap, at most 2 new main buys per batch, each mint
tried once ever -- a stopped-out mint is never re-entered, so there is
no revenge churn on the same token. Exits are mechanical: +70%
take-profit, -22% hard stop, a trailing stop that arms once a position
has peaked above +35% and fires on an 18% pullback from that peak, and
a 9,000-slot time cap. A drawdown guard halts new main buys if marked
equity falls to 70% of starting cash.

The scout lane exists only for the breadth guardrail: paced 0.015 SOL
round trips on up to 26 distinct liquid mints, spread across the window
instead of scrambled for at the end, exiting at +30% / -16% / 4,500
slots. Everything flattens in the last 2,000 slots of the 54,000-slot
window. Paper only, through vendor/makefun_bot.py; no clock and no
randomness, so the same batch stream always yields the same orders.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
WINDOW_SLOTS = 54_000
FLATTEN_FROM = WINDOW_SLOTS - 2_000
NO_NEW_BUYS_AFTER = WINDOW_SLOTS - 8_000
MIN_BUY = SOL // 100  # 0.01 SOL, the harness minimum / round-trip floor
BUY_SLIPPAGE_BPS = 1_200
SELL_SLIPPAGE_BPS = 2_000

MAX_OPEN = 5
MAX_BUYS_PER_BATCH = 2
DRAWDOWN_FLOOR = 0.70

# Scout lane: breadth guardrail (20+ distinct round trips), bought cheap.
SCOUT_STAKE = 15_000_000
SCOUT_TARGET = 26
SCOUT_EXIT = (1.30, 0.84, 4_500)  # take-profit, stop, max age in slots

# Entry filters: proven traction, momentum alive, orderly regime.
MIN_RESERVE = 25 * SOL
MIN_TRADES = 40
MIN_BUYS = 22
BUY_VOL_FACTOR = 1.5
RUN_RANGE = (1.30, 3.00)    # price vs first print
PEAK_FLOOR = 0.88           # price within 12% of its peak
MAX_COIN_AGE = 12_000       # slots since first seen; older = stale

# Volatility regime: judged on the coin's recent observed price steps.
VOL_SAMPLES = 8             # steps considered
VOL_MIN_STEPS = 4           # fewer than this = regime unproven, skip
VOL_MEAN_MAX = 0.07         # mean |log step| ceiling
VOL_STEP_MAX = 0.20         # any single |log step| ceiling
VOL_LAST_MAX = 0.12         # most recent step: no chasing a vertical print
SAMPLE_KEEP = 24            # price samples retained per mint

# Exits.
TAKE_PROFIT = 1.70
STOP_LOSS = 0.78
TRAIL_ARM = 1.35            # trailing stop arms after a +35% peak ...
TRAIL_FACTOR = 0.82         # ... and fires on an 18% pullback from it
MAX_HOLD_SLOTS = 9_000

# Run state: a pure function of the batches seen so far.
first_slot = None
start_cash = None
last_scout_slot = -10**9
stats = {}        # mint -> first/peak price, first_seen, flow, price samples
tried = set()     # mints the main lane already bought (one shot, no re-entry)
scouted = set()   # distinct mints bought by either lane (breadth count)
held_kind = {}    # mint -> "main" or "scout"
entry_slot = {}   # mint -> slot its buy order went out
peak_ratio = {}   # mint -> best price-over-entry ratio while held


def price(curve):
    """Spot price in lamports per token unit, from virtual reserves."""
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def stat_for(mint, slot):
    st = stats.get(mint)
    if st is None:
        st = stats[mint] = {
            "first_price": 0.0, "peak_price": 0.0, "first_seen": slot,
            "buys": 0, "sells": 0, "buy_vol": 0, "sell_vol": 0,
            "samples": [],
        }
    return st


def observe(state, batch):
    """Fold this batch's trades into per-mint stats; return touched mints.

    Only touched mints can be entry candidates: a coin nobody traded this
    batch has stale reserves, and scanning every curve ever seen would get
    slower as the window fills up. Each touched mint also records one price
    sample per batch, which is what the volatility regime is judged on.
    """
    touched = []
    seen = set()
    for event in batch["events"]:
        mint = event["mint"]
        st = stat_for(mint, state.slot)
        if event["event"] == "TradeEvent":
            amount = int(event.get("sol_amount") or event.get("quote_amount") or 0)
            if event.get("is_buy"):
                st["buys"] += 1
                st["buy_vol"] += amount
            else:
                st["sells"] += 1
                st["sell_vol"] += amount
        if mint not in seen:
            seen.add(mint)
            touched.append(mint)
            p = price(state.curves.get(mint))
            if p > 0:
                if st["first_price"] == 0.0:
                    st["first_price"] = p
                st["peak_price"] = max(st["peak_price"], p)
                samples = st["samples"]
                samples.append(p)
                if len(samples) > SAMPLE_KEEP:
                    del samples[: len(samples) - SAMPLE_KEEP]
    return touched


def regime_ok(st):
    """True when recent price steps are orderly enough to trade.

    Steps are log ratios between consecutive batch samples. A coin whose
    typical step is huge, or that just printed one vertical step, will
    whipsaw a -22% stop before the trend can pay for the fees; a coin
    with too few samples has no proven regime at all.
    """
    samples = st["samples"][-(VOL_SAMPLES + 1):]
    if len(samples) - 1 < VOL_MIN_STEPS:
        return False
    steps = [abs(math.log(b / a)) for a, b in zip(samples, samples[1:]) if a > 0 and b > 0]
    if len(steps) < VOL_MIN_STEPS:
        return False
    if steps[-1] > VOL_LAST_MAX:
        return False
    if max(steps) > VOL_STEP_MAX:
        return False
    return sum(steps) / len(steps) <= VOL_MEAN_MAX


def equity(state):
    """Cash plus open positions marked at current curve price."""
    total = state.cash
    for mint, held in state.positions.items():
        total += int(price(state.curves.get(mint)) * held.token_amount)
    return total


def stake_for(reserve):
    """Bigger proven coins earn a bigger ticket; the size cap still binds."""
    if reserve >= 50 * SOL:
        return 450_000_000
    if reserve >= 35 * SOL:
        return 350_000_000
    return 250_000_000


def exits(state, elapsed, pending_mints):
    """Sell orders for positions hitting TP / stop / trailing / age / flatten."""
    orders = []
    flattening = elapsed >= FLATTEN_FROM
    for mint in sorted(state.positions):
        if mint in pending_mints:
            continue
        held = state.positions[mint]
        curve = state.curves.get(mint)
        if curve is None or held.cost_lamports <= 0 or held.token_amount <= 0:
            continue
        if curve.complete:
            continue  # the replay closes completed curves itself
        ratio = price(curve) / (held.cost_lamports / held.token_amount)
        peak_ratio[mint] = max(peak_ratio.get(mint, ratio), ratio)
        age = state.slot - entry_slot.get(mint, state.slot)
        if held_kind.get(mint) == "scout":
            tp, sl, max_age = SCOUT_EXIT
            trailing = False
        else:
            tp, sl, max_age = TAKE_PROFIT, STOP_LOSS, MAX_HOLD_SLOTS
            trailing = peak_ratio[mint] >= TRAIL_ARM and ratio < peak_ratio[mint] * TRAIL_FACTOR
        if (flattening or ratio >= tp or ratio <= sl
                or trailing or age > max_age):
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": held.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
    return orders


def candidates(state, touched, pending_mints):
    """Touched mints clearing traction + regime filters, best score first.

    Score rewards deep reserves and decisive buyer dominance, and mildly
    penalises step volatility inside the allowed band, so among several
    qualifying coins the calmest deep one is bought first.
    """
    ranked = []
    for mint in touched:
        if mint in tried or mint in state.positions or mint in pending_mints:
            continue
        curve = state.curves.get(mint)
        st = stats[mint]
        if curve is None or curve.complete or st["first_price"] <= 0:
            continue
        if state.slot - st["first_seen"] > MAX_COIN_AGE:
            continue
        p = price(curve)
        run = p / st["first_price"]
        if (curve.real_quote_reserves >= MIN_RESERVE
                and curve.trades >= MIN_TRADES
                and RUN_RANGE[0] <= run <= RUN_RANGE[1]
                and p >= st["peak_price"] * PEAK_FLOOR
                and st["buys"] >= MIN_BUYS
                and st["buy_vol"] > st["sell_vol"] * BUY_VOL_FACTOR
                and regime_ok(st)):
            dominance = st["buy_vol"] / max(1, st["buy_vol"] + st["sell_vol"])
            samples = st["samples"][-(VOL_SAMPLES + 1):]
            steps = [abs(math.log(b / a)) for a, b in zip(samples, samples[1:])]
            mean_step = sum(steps) / max(1, len(steps))
            calm = 1.0 - min(mean_step / VOL_MEAN_MAX, 1.0) * 0.25
            ranked.append((curve.real_quote_reserves * dominance * calm, mint))
    return [mint for _, mint in sorted(ranked, reverse=True)]


def scout_candidates(state, touched, pending_mints, selling, late):
    """Touched mints liquid enough for a scout ticket, richest first.

    The bar drops late in the window (3 SOL / 3 trades instead of 8 / 8):
    early on there is time to be picky, late the priority is completing
    the distinct-mint target before the flatten.
    """
    min_reserve = (3 if late else 8) * SOL
    min_trades = 3 if late else 8
    ranked = []
    for mint in touched:
        if (mint in scouted or mint in state.positions
                or mint in pending_mints or mint in selling):
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if curve.real_quote_reserves >= min_reserve and curve.trades >= min_trades:
            ranked.append((curve.real_quote_reserves, mint))
    return [mint for _, mint in sorted(ranked, reverse=True)]


def on_batch(state, batch):
    global first_slot, start_cash, last_scout_slot
    if first_slot is None:
        first_slot = state.slot
        start_cash = state.cash
    elapsed = state.slot - first_slot
    touched = observe(state, batch)
    cap = state.hello["caps"]["max_orders_per_batch"]
    pending_mints = {p.order["mint"] for p in state.pending.values()}

    orders = exits(state, elapsed, pending_mints)
    if elapsed >= FLATTEN_FROM:
        return orders[:cap]
    selling = {o["mint"] for o in orders}
    free = state.free_cash_lamports()
    fee = state.tx_fee_lamports()
    slots = min(MAX_OPEN, state.hello["caps"].get("max_open_positions", MAX_OPEN))
    committed = state.committed_position_count()
    buys = 0

    # Main lane, unless the drawdown guard has tripped or the window is
    # too far gone for a fresh position to mature.
    main_allowed = (elapsed <= NO_NEW_BUYS_AFTER
                    and equity(state) > start_cash * DRAWDOWN_FLOOR)
    for mint in candidates(state, touched, pending_mints) if main_allowed else []:
        if len(orders) >= cap or buys >= MAX_BUYS_PER_BATCH or committed >= slots:
            break
        curve = state.curves[mint]
        amount = min(stake_for(curve.real_quote_reserves), state.max_buy_lamports(mint))
        if amount < MIN_BUY or free < amount + fee:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        tried.add(mint)
        scouted.add(mint)  # a main mint also counts toward breadth
        held_kind[mint] = "main"
        entry_slot[mint] = state.slot
        peak_ratio[mint] = 1.0
        free -= amount + fee
        committed += 1
        buys += 1

    # Scout lane, paced: one ticket per 1,200 slots early; late in the
    # window several may go in one batch so the target still completes.
    if len(scouted) < SCOUT_TARGET and len(orders) < cap:
        late = elapsed > WINDOW_SLOTS * 0.55
        pace = 400 if late else 1_200
        if state.slot - last_scout_slot >= pace:
            for mint in scout_candidates(state, touched, pending_mints, selling, late):
                if (len(orders) >= cap or committed >= slots
                        or len(scouted) >= SCOUT_TARGET):
                    break
                amount = min(SCOUT_STAKE, state.max_buy_lamports(mint))
                if amount < MIN_BUY or free < amount + fee:
                    continue
                orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                               "max_slippage_bps": BUY_SLIPPAGE_BPS})
                scouted.add(mint)
                held_kind[mint] = "scout"
                entry_slot[mint] = state.slot
                peak_ratio[mint] = 1.0
                free -= amount + fee
                committed += 1
                last_scout_slot = state.slot
                if not late:
                    break
    return orders[:cap]


if __name__ == "__main__":
    makefun_bot.run(on_batch)
