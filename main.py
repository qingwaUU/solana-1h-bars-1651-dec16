"""Washout Swap Rotation, Bounce-Velocity Ranking, Coordinate-Tuned Exits.

Deterministic two-tier washout strategy for agent-fun/bars-replay/v1.
Pure Python standard library: no clock, environment, randomness, or
network access. Every decision is a pure function of the bars seen.
"""

import os
import sys

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
)
import makefun_bars  # noqa: E402

# ---------------------------------------------------------------------------
# Bookkeeping (module level, persists across batches)
# ---------------------------------------------------------------------------

_history = {}        # symbol -> list of closes (floats), warmup included
_track = {}          # symbol -> {"entry_t", "entry_px", "peak", "tier"}
_cooldown_until = {}  # symbol -> last bar index still cooling down
_t = 0               # bar index counting only non-warmup batches, from 0
_orders_sent = 0     # total orders sent across all bars (before cap)

# ---------------------------------------------------------------------------
# Parameters (coordinate-tuned; see README)
# ---------------------------------------------------------------------------

# tier -> (take_profit, stop, trail, trail_arm, max_hold_bars)
_TIER_PARAMS = {
    "deep": (0.036, 0.040, 0.030, 0.012, 24),
    "shal": (0.018, 0.030, 0.018, 0.010, 21),
}
_ENTRY_SIZE = 0.245        # fraction of equity per entry, both tiers
_PER_NAME_CAP = 0.245      # fraction of equity, per-symbol cap
_EXPOSURE_CAP = 0.97       # fraction of equity, gross exposure cap
_SHALLOW_RESERVE = 0.60    # skip shallow entries above this held value
_MAX_POSITIONS = 6
_MIN_ORDER = 10_000_000    # $10 in quote units
_FLOOR_SIZE = 0.06         # activity-floor buy, fraction of equity


def _gain(state, sym, holding):
    """Unrealised gain of a holding at the latest close (0 if no cost)."""
    if not holding.cost:
        return 0.0
    return state.value(sym, holding.qty) / holding.cost - 1.0


def _features(closes):
    """Return feature dict for a close history, or None if too short."""
    if len(closes) < 8:
        return None
    feats = {}
    for h in (1, 6, 8, 24):
        if len(closes) > h:
            feats["r%d" % h] = closes[-1] / closes[-1 - h] - 1.0
        else:
            feats["r%d" % h] = closes[-1] / closes[0] - 1.0
    for h in (8, 24):
        window = closes[-h:]
        feats["dd%d" % h] = closes[-1] / max(window) - 1.0
    return feats


def on_batch(state, batch):
    global _t, _orders_sent

    # Record history for every symbol on every batch, warmup included.
    for sym in state.symbols:
        close = state.close(sym)
        if close is None:
            continue
        _history.setdefault(sym, []).append(float(close))

    if state.warming_up:
        return []

    t = _t
    _t += 1

    # Clear tracking for symbols no longer held (checked at bar start).
    for sym in list(_track):
        if sym not in state.positions and _track[sym]["entry_t"] < t:
            del _track[sym]

    feats = {}
    for sym in state.symbols:
        f = _features(_history.get(sym, []))
        if f is not None:
            feats[sym] = f

    sells = []
    buys = []
    selling = set()

    # ------------------------------------------------------------------
    # Exits first, in sorted symbol order.
    # ------------------------------------------------------------------
    for sym in sorted(state.positions):
        holding = state.positions[sym]
        raw_close = state.close(sym)
        if raw_close is None:
            continue
        close = float(raw_close)
        track = _track.get(sym)
        if track is None:
            track = {
                "entry_t": t,
                "entry_px": close,
                "peak": close,
                "tier": "deep",
            }
            _track[sym] = track
        if close > track["peak"]:
            track["peak"] = close

        gain = _gain(state, sym, holding)
        take_profit, stop, trail, arm, hold = _TIER_PARAMS[track["tier"]]

        peak_gain = track["peak"] / track["entry_px"] - 1.0
        should_exit = (
            gain < -stop
            or gain > take_profit
            or (close < track["peak"] * (1.0 - trail) and peak_gain > arm)
            or (t - track["entry_t"]) >= hold
        )
        if should_exit:
            sells.append(
                {
                    "side": "sell",
                    "symbol": sym,
                    "qty": holding.qty,
                    "max_slippage_bps": 10000,
                }
            )
            selling.add(sym)
            _cooldown_until[sym] = t + (4 if gain > 0 else 6)
            # Tracking intentionally kept; the bar-start clearing rule
            # removes it once the position is gone, and a rejected sell
            # re-triggers on the next bar.

    # ------------------------------------------------------------------
    # Swap rotation: recycle the least-washed profitable holding into a
    # fresh deep washout. At most one swap sell per bar.
    # ------------------------------------------------------------------
    held_ns = [s for s in state.positions if s not in selling]
    deep_candidates = [
        sym
        for sym in state.symbols
        if sym in feats
        and sym not in state.positions
        and sym not in selling
        and t > _cooldown_until.get(sym, -1)
        and (feats[sym]["r8"] <= -0.035 or feats[sym]["r24"] <= -0.050)
    ]
    if deep_candidates and len(held_ns) >= 4:

        def _r24(sym):
            return feats[sym]["r24"] if sym in feats else -9.0

        worst = sorted(held_ns, key=lambda s: (-_r24(s), s))[0]
        holding = state.positions[worst]
        gain_worst = _gain(state, worst, holding)
        freshest_r24 = min(feats[s]["r24"] for s in deep_candidates)
        if gain_worst > 0 and _r24(worst) > freshest_r24 + 0.02:
            sells.append(
                {
                    "side": "sell",
                    "symbol": worst,
                    "qty": holding.qty,
                    "max_slippage_bps": 10000,
                }
            )
            selling.add(worst)
            _cooldown_until[worst] = t + 4
            # Tracking intentionally kept, as with exits.

    # ------------------------------------------------------------------
    # Entries: two-tier washout, bounce-velocity ranking.
    # ------------------------------------------------------------------
    candidates = []  # (sort_key, symbol, tier)
    for sym in state.symbols:
        if sym in state.positions or sym in selling:
            continue
        if t <= _cooldown_until.get(sym, -1):
            continue
        f = feats.get(sym)
        if f is None:
            continue
        if f["r8"] <= -0.035 or f["r24"] <= -0.050:
            tier = "deep"
        elif f["r6"] <= -0.025 and f["r1"] >= 0:
            tier = "shal"
        else:
            continue
        key = -(f["r1"] - f["r6"]) + (0 if tier == "deep" else 1)
        candidates.append((key, sym, tier))
    candidates.sort(key=lambda item: (item[0], item[1]))

    budget = int(state.cash * 0.995)
    held_val = sum(
        state.value(sym, state.positions[sym].qty)
        for sym in state.positions
        if sym not in selling
    )
    exposure_room = _EXPOSURE_CAP * state.equity - held_val
    effective = len([s for s in state.positions if s not in selling])
    bought = set()

    for _key, sym, tier in candidates:
        if effective >= _MAX_POSITIONS:
            break
        # Shallow reserve: shallow dips only spend the first part of
        # the book; held_val is the pre-buy figure, never updated here.
        if tier == "shal" and held_val > _SHALLOW_RESERVE * state.equity:
            continue
        amount = int(
            min(
                _ENTRY_SIZE * state.equity,
                budget,
                exposure_room,
                _PER_NAME_CAP * state.equity - 0,
            )
        )
        if amount < _MIN_ORDER:
            continue
        buys.append(
            {
                "side": "buy",
                "symbol": sym,
                "notional_quote_units": amount,
                "max_slippage_bps": 10000,
            }
        )
        budget -= amount
        exposure_room -= amount
        effective += 1
        bought.add(sym)
        close = float(state.close(sym))
        _track[sym] = {
            "entry_t": t,
            "entry_px": close,
            "peak": close,
            "tier": tier,
        }

    # ------------------------------------------------------------------
    # Activity floor: keep a quiet window above the minimum-trade bar.
    # ------------------------------------------------------------------
    orders_so_far = len(sells) + len(buys)
    if (
        t >= 34
        and (_orders_sent + orders_so_far) < 12
        and t % 4 == 0
        and effective < _MAX_POSITIONS
    ):
        pool = [
            sym
            for sym in state.symbols
            if sym in feats
            and sym not in state.positions
            and sym not in selling
            and sym not in bought
            and t > _cooldown_until.get(sym, -1)
        ]
        if pool:
            sym = sorted(
                pool,
                key=lambda s: (min(feats[s]["dd8"], feats[s]["dd24"]), s),
            )[0]
            amount = int(
                min(
                    _FLOOR_SIZE * state.equity,
                    budget,
                    exposure_room,
                    _PER_NAME_CAP * state.equity - 0,
                )
            )
            if amount >= _MIN_ORDER:
                buys.append(
                    {
                        "side": "buy",
                        "symbol": sym,
                        "notional_quote_units": amount,
                        "max_slippage_bps": 10000,
                    }
                )
                budget -= amount
                exposure_room -= amount
                effective += 1
                bought.add(sym)
                close = float(state.close(sym))
                _track[sym] = {
                    "entry_t": t,
                    "entry_px": close,
                    "peak": close,
                    "tier": "deep",
                }

    orders = sells + buys
    _orders_sent += len(orders)
    return orders[:16]


if __name__ == "__main__":
    makefun_bars.run(on_batch)
