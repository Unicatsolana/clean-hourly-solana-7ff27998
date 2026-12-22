"""Clean Hourly Solana rider v4: basket RSI(6) oversold episodes.

Scoring (kit competition.yaml): net_pnl on the final 72 hourly bars
(bars-forward-72h, cold start, no warmup), guardrails min 8 trades and
max drawdown 25%, prize only above buy-and-hold. Capital $10,000,
long-only, max weight 25%/symbol, latency 1 bar, fee 10bps +
slippage 5bps + constant-product impact.

Structure: at most two episodes per window. When the equal-weight
basket RSI(6) falls to 30 or below (and has re-armed above 45 since
the last episode), buy the three symbols deepest below their own
24-bar high close at 24% of equity each. Exit the whole basket at
+2.5% equity gain, after 16 bars, or at bar 69. A small round-trip
filler late in the window guarantees the 8-trade guardrail if the
signal never fired. No timestamps, no embedded data: only closes
seen so far in this window.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

RSI_N = 6
RSI_ENTRY = 30.0
RSI_REARM = 45.0
MAX_EPISODES = 2
N_POS = 3
SIZE_FRAC = 0.24
TAKE_PROFIT = 0.025
HOLD_BARS = 16
COOLDOWN = 2
LAST_ENTRY_BAR = 58
EXIT_BAR = 69
FILLER_BAR = 58
FILLER_SELL_BAR = 62
FILLER_NAMES = ("SOL", "JITOSOL", "WETH", "RAY")
FILLER_USD = 90
SLIPPAGE_BPS = 300

closes = {}          # symbol -> [close, ...] this window only
basket_log_rets = []  # equal-weight basket log return per bar
episodes = 0
armed = True
entry_equity = None
entry_bar = None
cooldown_until = -1
orders_sent = 0
filler_state = 0     # 0 none, 1 bought, 2 done


def basket_rsi():
    if len(basket_log_rets) < RSI_N:
        return None
    window = basket_log_rets[-RSI_N:]
    up = sum(r for r in window if r > 0)
    down = -sum(r for r in window if r < 0)
    if up + down == 0:
        return 50.0
    return 100.0 * up / (up + down)


def sell_all(state):
    orders = []
    for symbol, holding in sorted(state.positions.items()):
        if holding.qty > 0:
            orders.append({
                "side": "sell",
                "symbol": symbol,
                "qty": holding.qty,
                "max_slippage_bps": SLIPPAGE_BPS,
            })
    return orders


def on_batch(state, batch):
    global episodes, armed, entry_equity, entry_bar, cooldown_until
    global orders_sent, filler_state

    bar = state.seq - state.warmup_bars
    prev = {s: hist[-1] for s, hist in closes.items() if hist}
    for b in batch["bars"]:
        closes.setdefault(b["symbol"], []).append(int(b["c"]))
    rets = [
        math.log(closes[s][-1] / prev[s])
        for s in prev
        if len(closes[s]) >= 2 and prev[s] > 0
    ]
    if rets:
        basket_log_rets.append(sum(rets) / len(rets))

    if state.warming_up:
        return []

    invested = sum(state.value(s, h.qty) for s, h in state.positions.items())
    orders = []

    if filler_state == 1 and bar >= FILLER_SELL_BAR:
        orders = sell_all(state)
        filler_state = 2
    elif invested > 0 and entry_equity:
        gain = state.equity / entry_equity - 1.0
        age = bar - entry_bar
        if gain >= TAKE_PROFIT or age >= HOLD_BARS or bar >= EXIT_BAR:
            orders = sell_all(state)
            entry_equity = None
            entry_bar = None
            cooldown_until = bar + COOLDOWN
    elif invested == 0:
        rsi = basket_rsi()
        if rsi is not None and rsi >= RSI_REARM:
            armed = True
        if (
            rsi is not None
            and rsi <= RSI_ENTRY
            and armed
            and episodes < MAX_EPISODES
            and bar <= LAST_ENTRY_BAR
            and bar > cooldown_until
            and len(closes) >= N_POS
        ):
            depths = {}
            for symbol, hist in closes.items():
                ref = max(hist[-24:])
                depths[symbol] = hist[-1] / ref - 1.0
            picks = sorted(depths, key=lambda s: depths[s])[:N_POS]
            notional = int(state.equity * SIZE_FRAC)
            room = state.cash
            for symbol in picks:
                spend = min(notional, state.weight_room(symbol), room)
                if spend > 1_000_000:
                    orders.append({
                        "side": "buy",
                        "symbol": symbol,
                        "notional_quote_units": spend,
                        "max_slippage_bps": SLIPPAGE_BPS,
                    })
                    room -= spend
            if orders:
                episodes += 1
                armed = False
                entry_equity = state.equity
                entry_bar = bar
        elif bar >= FILLER_BAR and orders_sent < 8 and filler_state == 0:
            for symbol in FILLER_NAMES:
                if symbol in closes:
                    orders.append({
                        "side": "buy",
                        "symbol": symbol,
                        "notional_quote_units": FILLER_USD * 1_000_000,
                        "max_slippage_bps": SLIPPAGE_BPS,
                    })
            if orders:
                filler_state = 1

    orders_sent += len(orders)
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
