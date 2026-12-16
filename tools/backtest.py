"""Replay a bars dataset through main.py exactly as the grader would.

Simulates agent-fun/bars-replay/v1 fills: orders decided on bar k fill at
bar k+1's open, moved by 5 bps slippage and constant-product impact
M = 1 + a/D1 (+ a/D2) against that bar's o_depth, minus a 10 bps fee.
Positions flatten at the final close against c_depth. Buy-and-hold is an
equal-weight basket of every symbol bought at the first fill.

Usage: python3 tools/backtest.py <dataset-dir> [--warmup N] [--slice A:B]
Prints bot vs buy-and-hold net PnL, max drawdown and trade count, plus the
sha256 of the bot's action log (run twice to check determinism).
"""

import gzip
import hashlib
import json
import os
import subprocess
import sys

CAPITAL = 10_000 * 10 ** 6
FEE_BPS = 10
SLIPPAGE_BPS = 5
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_dataset(path):
    with open(os.path.join(path, "manifest.json")) as f:
        manifest = json.load(f)
    symbols, bars = [], {}
    for entry in manifest["symbols"]:
        sym = entry["symbol"]
        symbols.append({"symbol": sym, "price_scale": entry["price_scale"],
                        "qty_scale": entry["qty_scale"]})
        with gzip.open(os.path.join(path, entry["file"]), "rt") as f:
            bars[sym] = [json.loads(line) for line in f if line.strip()]
    times = sorted({b["t"] for series in bars.values() for b in series})
    by_time = {t: {} for t in times}
    for sym, series in bars.items():
        for bar in series:
            by_time[bar["t"]][sym] = bar
    return symbols, times, by_time


class Account:
    def __init__(self, symbols):
        self.meta = {s["symbol"]: s for s in symbols}
        self.cash = CAPITAL
        self.positions = {}   # symbol -> [qty, cost]
        self.latest = {}      # symbol -> bar
        self.trades = 0
        self.peak = CAPITAL
        self.max_dd = 0.0

    def value(self, sym, qty, price_int):
        m = self.meta[sym]
        return qty * price_int * 10 ** 6 // 10 ** (m["qty_scale"] + m["price_scale"])

    def equity(self):
        total = self.cash
        for sym, (qty, _cost) in self.positions.items():
            if sym in self.latest:
                total += self.value(sym, qty, int(self.latest[sym]["c"]))
        return total

    def mark(self):
        eq = self.equity()
        self.peak = max(self.peak, eq)
        if self.peak > 0:
            self.max_dd = max(self.max_dd, 1.0 - eq / self.peak)
        return eq

    @staticmethod
    def impact_factor(amount_usdc, depth_raw):
        return 1.0 + sum(amount_usdc / (int(d) / 1e6) for d in depth_raw)

    def fill(self, order, bar):
        """Execute one order at `bar`'s open; return a fill dict."""
        sym, side = order["symbol"], order["side"]
        base = {"client_id": order.get("client_id", "x"), "symbol": sym, "side": side}
        if bar is None:
            return {**base, "status": "rejected", "reason": "no_bar"}
        open_px = int(bar["o"])
        if side == "buy":
            notional = int(order["notional_quote_units"])
            if notional > self.cash:
                return {**base, "status": "rejected", "reason": "insufficient_cash"}
            if notional < 10 ** 6:
                return {**base, "status": "rejected", "reason": "below_min_notional"}
            held = self.positions.get(sym, [0, 0])
            if self.value(sym, held[0], open_px) + notional > 0.25 * max(self.equity(), 1):
                return {**base, "status": "rejected", "reason": "max_weight"}
            fee = notional * FEE_BPS // 10_000
            net = notional - fee
            m = self.impact_factor(net / 1e6, bar["o_depth"])
            eff_px = open_px * (1 + SLIPPAGE_BPS / 10_000) * m
            meta = self.meta[sym]
            qty = int(net * 10 ** (meta["qty_scale"] + meta["price_scale"] - 6) / eff_px)
            if qty <= 0:
                return {**base, "status": "rejected", "reason": "zero_amount"}
            self.cash -= notional
            self.positions[sym] = [held[0] + qty, held[1] + notional]
        else:
            held = self.positions.get(sym)
            qty = int(order["qty"])
            if held is None or qty > held[0]:
                return {**base, "status": "rejected", "reason": "insufficient_position"}
            gross_at_open = self.value(sym, qty, open_px)
            m = self.impact_factor(gross_at_open / 1e6, bar["o_depth"])
            proceeds = int(gross_at_open * (1 - SLIPPAGE_BPS / 10_000) / m)
            proceeds -= proceeds * FEE_BPS // 10_000
            self.cash += proceeds
            cost_out = held[1] * qty // held[0] if held[0] else 0
            if qty == held[0]:
                del self.positions[sym]
            else:
                self.positions[sym] = [held[0] - qty, held[1] - cost_out]
        self.trades += 1
        return {**base, "status": "filled"}

    def flatten(self):
        for sym in sorted(list(self.positions)):
            bar = self.latest.get(sym)
            if bar is None:
                continue
            qty, _cost = self.positions.pop(sym)
            gross = self.value(sym, qty, int(bar["c"]))
            m = self.impact_factor(gross / 1e6, bar["c_depth"])
            proceeds = int(gross / m)
            proceeds -= proceeds * FEE_BPS // 10_000
            self.cash += proceeds
            self.trades += 1

    def wire(self):
        return {"cash_quote_units": str(self.cash),
                "equity_quote_units": str(self.equity()),
                "positions": [{"symbol": s, "qty": str(q), "cost_quote_units": str(c)}
                              for s, (q, c) in sorted(self.positions.items())]}


def hello(symbols, warmup):
    msg = {"type": "hello", "protocol": "agent-fun/bars-replay/v1", "seed": "7",
           "capital": {"quote": "USDC", "quote_scale": 6, "quote_units": str(CAPITAL)},
           "symbols": symbols,
           "caps": {"max_open_positions": 10, "max_orders_per_bar": 16,
                    "max_weight_bps": 2500, "shorts": False, "leverage": False},
           "fees": {"fee_bps": FEE_BPS, "slippage_bps": SLIPPAGE_BPS,
                    "min_notional_quote_units": "1000000"}}
    if warmup:
        msg["warmup_bars"] = warmup
    return msg


def run_bot(symbols, times, by_time, warmup=0):
    acct = Account(symbols)
    proc = subprocess.Popen([sys.executable, "-P", "-s", os.path.join(REPO, "main.py")],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    log = hashlib.sha256()
    pending = []
    proc.stdin.write(json.dumps(hello(symbols, warmup)) + "\n")
    proc.stdin.flush()
    for seq, t in enumerate(times):
        bars = by_time[t]
        fills = []
        for order in pending:
            fills.append(acct.fill(order, bars.get(order["symbol"])))
        pending = []
        for sym, bar in bars.items():
            acct.latest[sym] = bar
        acct.mark()
        wire_bars = [{"symbol": s, **{k: bars[s][k] for k in
                                      ("t", "o", "h", "l", "c", "o_depth", "c_depth")}}
                     for s in sorted(bars)]
        batch = {"type": "batch", "seq": seq, "t": t, "bars": wire_bars,
                 "fills": fills, "account": acct.wire()}
        proc.stdin.write(json.dumps(batch) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        if not line:
            raise RuntimeError(f"bot died at seq {seq}")
        log.update(line.encode())
        reply = json.loads(line)
        assert reply["seq"] == seq, reply
        orders = reply["orders"]
        assert len(orders) <= 16
        if seq >= warmup and seq < len(times) - 1:
            pending = orders
    acct.flatten()
    acct.mark()
    done = {"type": "done", "seq": len(times), "account": acct.wire()}
    proc.stdin.write(json.dumps(done) + "\n")
    proc.stdin.flush()
    proc.stdin.close()
    proc.wait(timeout=30)
    return acct, log.hexdigest()


def run_buy_and_hold(symbols, times, by_time, warmup=0):
    acct = Account(symbols)
    per = CAPITAL // len(symbols)
    for seq, t in enumerate(times):
        bars = by_time[t]
        if seq == warmup + 1:  # orders decided on first scored bar fill here
            for s in sorted(bars):
                acct.fill({"side": "buy", "symbol": s,
                           "notional_quote_units": per, "client_id": "bh"},
                          bars[s])
        for sym, bar in bars.items():
            acct.latest[sym] = bar
        acct.mark()
    acct.flatten()
    acct.mark()
    return acct


def report(label, symbols, times, by_time, warmup=0):
    bot, sha = run_bot(symbols, times, by_time, warmup)
    bh = run_buy_and_hold(symbols, times, by_time, warmup)
    print(f"{label}: bars={len(times)} warmup={warmup}")
    print(f"  bot  pnl=${(bot.cash - CAPITAL) / 1e6:,.2f} maxDD={bot.max_dd:.2%} "
          f"trades={bot.trades} log_sha256={sha}")
    print(f"  b&h  pnl=${(bh.cash - CAPITAL) / 1e6:,.2f} maxDD={bh.max_dd:.2%} "
          f"trades={bh.trades}")
    return bot, bh, sha


if __name__ == "__main__":
    dataset = sys.argv[1]
    symbols, times, by_time = load_dataset(dataset)
    n = len(times)
    report("full", symbols, times, by_time)
    report("first-half", symbols, times[: n // 2], by_time)
    report("second-half", symbols, times[n // 2:], by_time)
    if n >= 136:
        report("warmup64+72", symbols, times, by_time, warmup=64)
        report("last-72", symbols, times[-72:], by_time)
