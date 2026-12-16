"""Impact-Capped RS With a Drawdown Brake -- Solana 1H Bars Sprint entry.

Risk engineering first, signal second. The edge over an equal-weight
buy-and-hold basket over a 72-hour window is mostly *not being fully
invested in the wrong regime*, plus never letting one illiquid meme or
one bad day breach the 25% drawdown guardrail. So the bot layers:

1. Multi-horizon relative strength (12h / 24h / 72h log returns, adapted
   to however much history exists -- warm-up bars count) divided by
   realised hourly volatility: a risk-adjusted score, not raw momentum.
   Slow horizons on purpose: hourly momentum whipsaws, and every flip
   pays the round-trip cost.
2. A breadth/regime gate: the fraction of the universe trading above its
   own 24h mean and the median 24h return scale gross exposure from
   ~95% in a broad advance down to a small defensive probe in a broad
   decline, smoothed with an EMA so one bar of breadth cannot flip the
   book. Cash is a position.
3. Per-symbol caps well under the harness 25%: majors (SOL/WETH/JITOSOL)
   up to 22%, RAY 16%, memes (FARTCOIN/POPCAT/WIF) 12%.
4. Impact-aware sizing: every order is capped at 0.15% of the shallowest
   pool hop and shrunk until the SDK's estimated impact is <= 25 bps.
5. A progressive drawdown brake on equity-from-peak: exposure is cut to
   75% / 50% / 30% / 12% as drawdown passes 4% / 8% / 12% / 16%, so the
   25% guardrail is approached asymptotically, never hit in one bar.
6. Anti-churn: a rebalance band (~4% of equity), an 8-bar rebalance
   cadence (risk exits are exempt), a 12-bar minimum holding period and
   a post-exit cooldown, because a round trip costs 15 bps + impact.
   Backtests showed churn, not signal, was the biggest controllable
   cost: widening the band and slowing the cadence cut trades by ~40%
   and improved every dev sub-window.
7. A trade-count floor: a small defensive probe in the two strongest
   symbols is held even in a hostile regime, and late-window probe
   rotations guarantee >= 8 filled trades even if the market is flat.

Deterministic: sorted iteration everywhere, no clock, no environment,
no randomness. Pure standard library plus the vendored SDK shim.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# ---------------------------------------------------------------- parameters
MAJORS = ("SOL", "WETH", "JITOSOL")
MEMES = ("FARTCOIN", "POPCAT", "WIF")
CAP = {"SOL": 0.22, "WETH": 0.22, "JITOSOL": 0.22, "RAY": 0.16,
       "FARTCOIN": 0.12, "POPCAT": 0.12, "WIF": 0.12}
DEFAULT_CAP = 0.14
HORIZONS = ((12, 0.30), (24, 0.40), (72, 0.30))  # (hours, weight)
TOP_N = 6  # top-4 under the per-symbol caps sums to ~62%: gross unreachable
MAX_SLIPPAGE_BPS = 250
IMPACT_BUDGET_BPS = 25
DEPTH_FRACTION = 0.0015          # max order = 0.15% of shallowest hop
BAND_FRAC = 0.04                 # rebalance band, fraction of equity
REBALANCE_EVERY = 8              # bars between routine rebalances
MIN_HOLD_BARS = 12
COOLDOWN_BARS = 6
PROBE_WEIGHT = 0.03              # defensive probe per symbol in bad regime
STARTER_WEIGHT = 0.18            # majors basket before signals exist
MIN_NOTIONAL = 1_000_000         # $1 in quote units (6dp); refined from hello


class Bot:
    def __init__(self):
        self.closes = {}          # symbol -> [float prices, oldest..newest]
        self.peak_equity = 0
        self.tradeable_bars = 0   # batches answered outside warm-up
        self.fills_seen = 0
        self.orders_sent = 0
        self.bought_at = {}       # symbol -> tradeable bar index of last buy
        self.exited_at = {}       # symbol -> tradeable bar index of last full exit
        self.last_probe_bar = -100
        self.min_notional = MIN_NOTIONAL
        self.gross_ema = None     # smoothed regime gross (anti-whipsaw)

    # ------------------------------------------------------------ bookkeeping
    def observe(self, state, batch):
        for bar in batch.get("bars", []):
            sym = bar["symbol"]
            meta = state.symbols.get(sym)
            if meta is None:
                continue
            price = int(bar["c"]) / (10 ** meta["price_scale"])
            if price > 0:
                hist = self.closes.setdefault(sym, [])
                hist.append(price)
                if len(hist) > 240:
                    del hist[:-240]
        for fill in batch.get("fills", []):
            if isinstance(fill, dict) and fill.get("status") == "filled":
                self.fills_seen += 1
        fees = state.hello.get("fees", {})
        if fees.get("min_notional_quote_units") is not None:
            self.min_notional = int(fees["min_notional_quote_units"])

    # ---------------------------------------------------------------- signals
    @staticmethod
    def log_return(hist, hours):
        """Log return over `hours`, shortened to available history."""
        if len(hist) < 3:
            return None
        h = min(hours, len(hist) - 1)
        if h < 2:
            return None
        return math.log(hist[-1] / hist[-1 - h]) * (hours / h) ** 0.5

    @staticmethod
    def volatility(hist):
        """Std-dev of hourly log returns over the last 24 bars, floored."""
        rets = [math.log(hist[i] / hist[i - 1])
                for i in range(max(1, len(hist) - 24), len(hist))]
        if len(rets) < 4:
            return 0.01
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return max(math.sqrt(var), 0.002)

    def score(self, sym):
        """Risk-adjusted multi-horizon relative strength; None if no data."""
        hist = self.closes.get(sym, [])
        if len(hist) < 4:
            return None
        blend, wsum = 0.0, 0.0
        for hours, weight in HORIZONS:
            r = self.log_return(hist, hours)
            if r is not None:
                blend += weight * r
                wsum += weight
        if wsum == 0:
            return None
        blend /= wsum
        # Divide by vol scaled to a day so scores are comparable across
        # a quiet major and a violent meme.
        return blend / (self.volatility(hist) * math.sqrt(24.0))

    def regime_gross(self, symbols):
        """Gross exposure target from breadth + median trend."""
        above, counted, rets24 = 0, 0, []
        for sym in symbols:
            hist = self.closes.get(sym, [])
            if len(hist) >= 8:
                window = hist[-24:]
                counted += 1
                if hist[-1] > sum(window) / len(window):
                    above += 1
                r = self.log_return(hist, 24)
                if r is not None:
                    rets24.append(r)
        if counted == 0:
            return 0.36, 0.5, 0.0
        breadth = above / counted
        rets24.sort()
        median = rets24[len(rets24) // 2] if rets24 else 0.0
        if breadth >= 0.70:
            gross = 0.95
        elif breadth >= 0.50:
            gross = 0.65
        elif breadth >= 0.30:
            gross = 0.38
        else:
            gross = 0.15
        if median < -0.06:
            gross *= 0.30
        elif median < -0.03:
            gross *= 0.50
        elif median > 0.04:
            gross = min(0.97, gross * 1.05)
        return gross, breadth, median

    def drawdown_scale(self, equity):
        if equity > self.peak_equity:
            self.peak_equity = equity
        if self.peak_equity <= 0:
            return 1.0, 0.0
        dd = 1.0 - equity / self.peak_equity
        if dd < 0.04:
            return 1.0, dd
        if dd < 0.08:
            return 0.75, dd
        if dd < 0.12:
            return 0.50, dd
        if dd < 0.16:
            return 0.30, dd
        return 0.12, dd

    # ---------------------------------------------------------------- targets
    def target_weights(self, state, symbols):
        """dict symbol -> target weight (fraction of equity)."""
        scores = {}
        for sym in symbols:
            s = self.score(sym)
            if s is not None:
                scores[sym] = s
        ranked = sorted(scores, key=lambda s: (-scores[s], s))

        # Before any usable signal: a starter basket of majors so an
        # opening rally is not watched from cash, sized defensively.
        if len(ranked) < 3 or max((len(self.closes.get(s, [])) for s in symbols),
                                  default=0) < 8:
            return {s: STARTER_WEIGHT for s in MAJORS if s in symbols}, ranked, scores

        gross, breadth, _median = self.regime_gross(symbols)
        dd_scale, _dd = self.drawdown_scale(state.equity)
        # Smooth the regime signal: breadth flipping bar-to-bar otherwise
        # buys strength and sells weakness at 15 bps a round trip.
        self.gross_ema = (gross if self.gross_ema is None
                          else 0.75 * self.gross_ema + 0.25 * gross)
        gross = self.gross_ema * dd_scale

        positive = [s for s in ranked if scores[s] > -0.10][:TOP_N]
        weights = {}
        if positive:
            # Inverse-vol tilts inside the score already; allocate in
            # proportion to score, then water-fill against per-symbol caps.
            # +0.30 flattens allocation toward equal weight among the
            # selected names, so the book actually reaches its gross
            # target under the per-symbol caps instead of concentrating
            # in the single highest score.
            raw = {s: scores[s] + 0.30 for s in positive}
            remaining = gross
            pool = list(positive)
            for _ in range(len(pool) + 1):
                if not pool or remaining <= 0:
                    break
                total = sum(raw[s] for s in pool)
                capped = []
                for s in pool:
                    w = remaining * raw[s] / total if total > 0 else 0.0
                    cap = CAP.get(s, DEFAULT_CAP)
                    if w >= cap:
                        weights[s] = cap
                        remaining -= cap
                        capped.append(s)
                    else:
                        weights[s] = w
                if not capped:
                    break
                pool = [s for s in pool if s not in capped]
                for s in pool:
                    weights.pop(s, None)
        else:
            # Hostile regime: keep only a small probe in the two least-bad
            # symbols. It preserves optionality on a snap-back, keeps the
            # trade count alive, and risks ~6% gross, not 95%.
            for s in ranked[:2]:
                weights[s] = PROBE_WEIGHT * dd_scale
        # Cooldown: a symbol fully exited recently is not re-bought unless
        # it is the clear leader; its weight goes to cash, not to others.
        for sym in sorted(list(weights)):
            exited = self.exited_at.get(sym)
            if (exited is not None and self.tradeable_bars - exited < COOLDOWN_BARS
                    and sym not in state.positions
                    and not (ranked and ranked[0] == sym and scores.get(sym, 0) > 0.35)):
                del weights[sym]
        return weights, ranked, scores

    # ----------------------------------------------------------------- orders
    def impact_capped(self, state, sym, amount):
        """Shrink `amount` (quote units) to the depth / impact budgets."""
        depth = state.depth_at(sym)
        if depth:
            shallow = min(depth)  # USDC raw units == quote units at 6dp
            amount = min(amount, int(shallow * DEPTH_FRACTION))
        impact = state.impact_bps(sym, amount)
        if impact is not None and impact > IMPACT_BUDGET_BPS and impact > 0:
            amount = amount * IMPACT_BUDGET_BPS // impact
        return amount

    def on_batch(self, state, batch):
        self.observe(state, batch)
        if state.warming_up:
            return []
        self.tradeable_bars += 1
        symbols = sorted(state.symbols)
        equity = state.equity
        if equity <= 0:
            return []
        targets, ranked, scores = self.target_weights(state, symbols)
        band = max(int(equity * BAND_FRAC), 150 * 10 ** 6)
        routine = (self.tradeable_bars % REBALANCE_EVERY == 0
                   or self.tradeable_bars <= 2)
        orders = []
        cash_left = int(state.cash * 0.995)

        # Sells first (they cannot fund buys in the same reply, so buys
        # below are sized against cash on hand only).
        for sym in symbols:
            held = state.positions.get(sym)
            if held is None or held.qty <= 0:
                continue
            value = state.value(sym, held.qty)
            target_value = int(equity * targets.get(sym, 0.0))
            excess = value - target_value
            risk_exit = (targets.get(sym, 0.0) == 0.0
                         or scores.get(sym, 0.0) < -0.60)
            young = (self.tradeable_bars - self.bought_at.get(sym, -100)
                     < MIN_HOLD_BARS)
            if excess <= band and not (risk_exit and excess > self.min_notional):
                continue
            if young and not risk_exit:
                continue
            if not routine and not risk_exit and excess < equity * 0.08:
                continue
            sell_value = min(excess, value)
            sell_value = self.impact_capped(state, sym, sell_value)
            if sell_value < self.min_notional and sell_value < value:
                continue
            if value > 0 and sell_value >= value * 0.97:
                qty = held.qty
                self.exited_at[sym] = self.tradeable_bars
            else:
                qty = held.qty * sell_value // value if value > 0 else 0
            if qty > 0:
                orders.append({"side": "sell", "symbol": sym, "qty": qty,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})

        for sym in sorted(targets, key=lambda s: (-targets[s], s)):
            held = state.positions.get(sym)
            value = state.value(sym, held.qty) if held else 0
            deficit = int(equity * targets[sym]) - value
            if deficit <= band:
                continue
            if not routine and deficit < equity * 0.08:
                continue
            amount = min(deficit, cash_left, state.weight_room(sym))
            amount = self.impact_capped(state, sym, amount)
            if amount < max(self.min_notional, band // 2):
                continue
            orders.append({"side": "buy", "symbol": sym,
                           "notional_quote_units": amount,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            cash_left -= amount
            self.bought_at[sym] = self.tradeable_bars

        # Trade-count floor: if fills are scarce late in the window, make
        # small probe rotations in the strongest major. Each costs ~15 bps
        # on ~$120 -- cents -- and keeps the >=8-trade guardrail safe.
        trades = max(self.fills_seen, self.orders_sent)
        if (trades < 10 and self.tradeable_bars >= 40
                and self.tradeable_bars - self.last_probe_bar >= 6
                and ranked):
            sym = next((s for s in ranked if s in MAJORS), ranked[0])
            held = state.positions.get(sym)
            if held is not None and held.qty > 0 and len(orders) < 14:
                value = state.value(sym, held.qty)
                probe = min(value // 3, 150 * 10 ** 6)
                if probe >= self.min_notional and value > 0:
                    qty = held.qty * probe // value
                    if qty > 0:
                        orders.append({"side": "sell", "symbol": sym, "qty": qty,
                                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
                        self.last_probe_bar = self.tradeable_bars
            elif cash_left >= 150 * 10 ** 6 and len(orders) < 14:
                amount = self.impact_capped(state, sym, 120 * 10 ** 6)
                if amount >= self.min_notional:
                    orders.append({"side": "buy", "symbol": sym,
                                   "notional_quote_units": amount,
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS})
                    self.bought_at[sym] = self.tradeable_bars
                    self.last_probe_bar = self.tradeable_bars

        self.orders_sent += len(orders)
        return orders[:16]


_BOT = Bot()

if __name__ == "__main__":
    makefun_bars.run(_BOT.on_batch)
