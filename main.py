"""Washout Swap Rotation With Shallow Reserve and Vol-Adjusted Ranking.

Deterministic, pure-stdlib strategy for agent-fun/bars-replay/v1.
Two-tier washout entries, swap rotation into fresh deep candidates,
a shallow-entry exposure reserve, and volatility-adjusted ranking.
No clock, environment, randomness, or network access.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

# Module-level bookkeeping, persisted across batches in one run.
_closes = {}          # symbol -> list[float] of closes, warmup included
_track = {}           # symbol -> {"entry_t", "entry_px", "peak", "tier"}
_cooldown_until = {}  # symbol -> bar index (default -1)
_t = 0                # bar index counting only non-warmup batches, from 0
_orders_sent = 0      # total orders sent (full count, before the 16 cap)

# Per-tier exit parameters: take-profit, stop magnitude, trailing-stop
# fraction, trail-arming peak gain, and maximum hold in bars.
_TIER_PARAMS = {
    "deep": {"tp": 0.036, "stop": 0.040, "trail": 0.020, "arm": 0.018, "hold": 40},
    "shal": {"tp": 0.025, "stop": 0.030, "trail": 0.018, "arm": 0.010, "hold": 21},
}

# Per-tier entry size as a fraction of equity.
_TIER_SIZE = {"deep": 0.245, "shal": 0.21}


def _sell_order(symbol, qty):
    return {
        "side": "sell",
        "symbol": symbol,
        "qty": int(qty),
        "max_slippage_bps": 10000,
    }


def _buy_order(symbol, amount):
    return {
        "side": "buy",
        "symbol": symbol,
        "notional_quote_units": amount,
        "max_slippage_bps": 10000,
    }


def _features(closes):
    """Return feature dict for one symbol, or None if fewer than 8 closes."""
    n = len(closes)
    if n < 8:
        return None
    last = closes[-1]

    def ret(h):
        if n > h:
            return last / closes[-1 - h] - 1.0
        return last / closes[0] - 1.0

    def drawdown(h):
        window = closes[-h:]
        return last / max(window) - 1.0

    returns = [
        closes[i] / closes[i - 1] - 1.0
        for i in range(max(1, n - 12), n)
    ]
    if len(returns) <= 2:
        vol12 = 0.0
    else:
        mean = sum(returns) / len(returns)
        variance = sum((r - mean) ** 2 for r in returns) / len(returns)
        vol12 = math.sqrt(variance)

    return {
        "r1": ret(1),
        "r6": ret(6),
        "r8": ret(8),
        "r24": ret(24),
        "dd8": drawdown(8),
        "dd24": drawdown(24),
        "vol12": vol12,
    }


def _gain(state, symbol, holding):
    if not holding.cost:
        return 0.0
    return state.value(symbol, holding.qty) / holding.cost - 1.0



def on_batch(state, batch):
    global _t, _orders_sent

    # Record history for every symbol on every batch, warmup included.
    for symbol in state.symbols:
        close = state.close(symbol)
        if close is None:
            continue
        _closes.setdefault(symbol, []).append(float(close))

    if state.warming_up:
        return []

    t = _t

    # Clear tracking for symbols no longer held (checked at bar start).
    for symbol in list(_track):
        if symbol not in state.positions and _track[symbol]["entry_t"] < t:
            del _track[symbol]

    feats = {}
    for symbol in state.symbols:
        f = _features(_closes.get(symbol, []))
        if f is not None:
            feats[symbol] = f

    sells = []
    buys = []
    selling = set()

    # --- Exits first, in sorted symbol order. ---
    for symbol in sorted(state.positions):
        holding = state.positions[symbol]
        close = state.close(symbol)
        if close is None:
            continue
        close_f = float(close)
        track = _track.get(symbol)
        if track is None:
            track = {
                "entry_t": t,
                "entry_px": close_f,
                "peak": close_f,
                "tier": "deep",
            }
            _track[symbol] = track
        else:
            track["peak"] = max(track["peak"], close_f)

        gain = _gain(state, symbol, holding)
        params = _TIER_PARAMS.get(track["tier"], _TIER_PARAMS["deep"])
        tp = params["tp"]
        stop = params["stop"]
        trail = params["trail"]
        arm = params["arm"]
        hold = params["hold"]

        peak_gain = track["peak"] / track["entry_px"] - 1.0 if track["entry_px"] else 0.0
        should_exit = (
            gain < -stop
            or gain > tp
            or (close_f < track["peak"] * (1.0 - trail) and peak_gain > arm)
            or (t - track["entry_t"]) >= hold
        )
        if should_exit:
            sells.append(_sell_order(symbol, holding.qty))
            selling.add(symbol)
            _cooldown_until[symbol] = t + (4 if gain > 0 else 6)
            # Tracking intentionally not deleted here.

    # --- Swap rotation: at most one sell per bar. ---
    held_ns = [s for s in state.positions if s not in selling]
    deep_candidates = [
        s
        for s, f in feats.items()
        if s not in state.positions
        and s not in selling
        and t > _cooldown_until.get(s, -1)
        and (f["r8"] <= -0.035 or f["r24"] <= -0.050)
    ]
    if deep_candidates and len(held_ns) >= 4:
        featured_held = [s for s in held_ns if s in feats]
        pool = featured_held if featured_held else held_ns
        # Largest r24 (least washed); tie-break by symbol name.
        worst = sorted(
            pool,
            key=lambda s: (-(feats[s]["r24"] if s in feats else -9), s),
        )[0]
        if worst in feats:
            gain_worst = _gain(state, worst, state.positions[worst])
            freshest = min(feats[s]["r24"] for s in deep_candidates)
            if gain_worst > 0 and feats[worst]["r24"] > freshest + 0.02:
                sells.append(_sell_order(worst, state.positions[worst].qty))
                selling.add(worst)
                _cooldown_until[worst] = t + 4
                # Tracking intentionally not deleted here.

    # --- Entries. ---
    candidates = []
    for symbol, f in feats.items():
        if symbol in state.positions or symbol in selling:
            continue
        if not t > _cooldown_until.get(symbol, -1):
            continue
        if f["r8"] <= -0.035 or f["r24"] <= -0.050:
            tier = "deep"
        elif f["r6"] <= -0.025 and f["r1"] >= 0:
            tier = "shal"
        else:
            continue
        rank_key = min(f["dd8"] * 1.2, f["dd24"]) / (0.004 + f["vol12"])
        candidates.append((rank_key, symbol, tier))
    candidates.sort(key=lambda item: (item[0], item[1]))

    budget = int(state.cash * 0.995)
    held_val = sum(
        state.value(s, state.positions[s].qty)
        for s in state.positions
        if s not in selling
    )
    exposure_room = 0.97 * state.equity - held_val
    effective_count = len([s for s in state.positions if s not in selling])
    bought_this_bar = set()

    for _rank_key, symbol, tier in candidates:
        if effective_count >= 6:
            break
        if tier == "shal" and held_val > 0.60 * state.equity:
            continue
        size = _TIER_SIZE[tier]
        amount = int(
            min(
                size * state.equity,
                budget,
                exposure_room,
                0.245 * state.equity - 0,
            )
        )
        if amount < 10_000_000:
            continue
        close = state.close(symbol)
        if close is None:
            continue
        buys.append(_buy_order(symbol, amount))
        budget -= amount
        exposure_room -= amount
        effective_count += 1
        bought_this_bar.add(symbol)
        close_f = float(close)
        _track[symbol] = {
            "entry_t": t,
            "entry_px": close_f,
            "peak": close_f,
            "tier": tier,
        }

    orders = sells + buys

    # --- Activity floor. ---
    if (
        t >= 34
        and (_orders_sent + len(orders)) < 12
        and t % 4 == 0
        and effective_count < 6
    ):
        floor_pool = [
            s
            for s in feats
            if s not in state.positions
            and s not in selling
            and s not in bought_this_bar
            and t > _cooldown_until.get(s, -1)
        ]
        if floor_pool:
            symbol = sorted(
                floor_pool,
                key=lambda s: (min(feats[s]["dd8"], feats[s]["dd24"]), s),
            )[0]
            amount = int(
                min(
                    0.06 * state.equity,
                    budget,
                    exposure_room,
                    0.245 * state.equity - 0,
                )
            )
            if amount >= 10_000_000:
                close = state.close(symbol)
                if close is not None:
                    buys.append(_buy_order(symbol, amount))
                    budget -= amount
                    exposure_room -= amount
                    effective_count += 1
                    bought_this_bar.add(symbol)
                    close_f = float(close)
                    _track[symbol] = {
                        "entry_t": t,
                        "entry_px": close_f,
                        "peak": close_f,
                        "tier": "deep",
                    }
                    orders = sells + buys

    _orders_sent += len(orders)
    _t += 1
    return orders[:16]


if __name__ == "__main__":
    makefun_bars.run(on_batch)
