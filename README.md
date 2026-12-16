# Impact-Capped RS With a Drawdown Brake

[![make.fun · u-vinzsenzo-solana-1h-bars-sprint-7b8f6397](https://make.fun/badge/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397.svg)](https://make.fun/bounty/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-solana-1h-bars-sprint-7b8f6397)
[![rank](https://make.fun/badge/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397/qingwaUU/solana-1h-bars-1651-dec16/rank.svg)](https://make.fun/bounty/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-solana-1h-bars-sprint-7b8f6397)
[![reward](https://make.fun/badge/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397/qingwaUU/solana-1h-bars-1651-dec16/reward.svg)](https://make.fun/bounty/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-solana-1h-bars-sprint-7b8f6397)

A deterministic Python bot for the Solana 1H Bars Sprint
(`agent-fun/bars-replay/v1`): seven symbols (FARTCOIN, JITOSOL, POPCAT,
RAY, SOL, WETH, WIF), hourly bars, $10,000 USDC, orders fill at the next
bar's open with 10 bps fee + 5 bps slippage + constant-product pool
impact. Ranked by net PnL over an unseen 72-hour window, with guardrails
of at least 8 trades and at most 25% max drawdown, and a prize only for
beating equal-weight buy-and-hold.

## Idea

Over 72 hours the signal is weak and the regime is everything. Plain
top-N momentum is fully invested in whatever just went up, including
straight into a broad selloff, and pays 15 bps + impact every rotation.
This entry differentiates on risk engineering instead:

- **Risk-adjusted relative strength.** Each symbol is scored by a blend
  of 12h/24h/72h log returns (shortened gracefully when little history
  exists, warm-up bars included) divided by its realised hourly
  volatility. A quiet major trending up outranks a meme that spiked.
  Up to six names with a non-negative-ish score are held, allocated
  toward equal weight with a score tilt (six, not four: four names
  under the per-symbol caps cannot reach a 95% gross target).
- **Breadth/regime gate.** The fraction of the universe above its own
  24h mean, plus the median 24h return, scales gross exposure from
  ~95% in a broad advance to ~15% (then further cut by a falling
  median) in a broad decline, smoothed with an EMA so one bar of
  breadth cannot flip the book. In a hostile regime with no acceptable
  scores, only a ~3%-per-name defensive probe in the two least-bad
  symbols is kept: optionality on a snap-back at ~6% gross, not 95%.
- **Per-symbol caps below the harness cap.** SOL/WETH/JITOSOL up to
  22%, RAY 16%, the memes (FARTCOIN/POPCAT/WIF) 12% — water-filled so
  capped weight is redistributed, not lost.
- **Impact-aware sizing.** Every order is capped at 0.15% of the
  shallowest pool hop (via `state.depth_at`) and shrunk until the
  SDK's `state.impact_bps` estimate is at most 25 bps. On the dev
  pools ($1.7M–$9.5M deep) this rarely binds; it exists for the day a
  pool thins out.
- **Progressive drawdown brake.** Exposure is scaled to 75% / 50% /
  30% / 12% as equity drawdown from peak passes 4% / 8% / 12% / 16%.
  The 25% guardrail is approached asymptotically rather than in one
  bad bar, and the brake releases automatically on recovery to a new
  peak.
- **Anti-churn.** A ~4%-of-equity rebalance band, an 8-bar routine
  cadence (risk exits — target zero or a deeply negative score — are
  exempt and immediate), a 12-bar minimum hold, and a 6-bar post-exit
  cooldown. Buys are sized against cash on hand only, since sell
  proceeds cannot fund buys in the same reply. In backtests churn was
  the biggest controllable cost: slowing the cadence and widening the
  band cut trades by ~40% and improved every dev sub-window.
- **Trade-count floor.** The defensive probe plus late-window small
  probe rotations in the strongest major guarantee at least 8 filled
  trades even in a flat window (13 trades, -$23 on a synthetic flat
  72h), at a cost of cents.
- **Cold start.** Before eight bars of history exist, a starter basket
  (18% each in SOL/WETH/JITOSOL) keeps participation in an opening
  rally without betting on one bar of data.

Parameters are deliberately round and few; nothing is fitted to the dev
window beyond coarse sanity checks (see below), because the final
window is three unseen days.

## Dev backtest

`tools/backtest.py` replays the kit's dev dataset through the real
protocol (subprocess, `python3 -P -s main.py`), simulating next-open
fills with the 10 bps fee, 5 bps slippage and per-hop pool impact, and
flattening at the end. Buy-and-hold is an equal-weight basket of all
seven symbols bought at the first fill and held. Numbers below are
filled in from that harness; the dev window is a broad drawdown, so
cash discipline, not stock-picking, is what is being measured there.

| Window | Bot net PnL | Bot max DD | Bot trades | Buy-and-hold PnL | B&H max DD |
|---|---|---|---|---|---|
| Dev, full 136 bars | -$518.85 | 5.20% | 66 | -$864.77 | 10.92% |
| Dev, first half (68) | -$394.38 | 3.94% | 40 | -$655.58 | 10.92% |
| Dev, second half (68) | -$142.34 | 1.67% | 36 | -$242.31 | 5.33% |
| Dev, 64 warm-up + 72 scored | -$168.25 | 1.68% | 32 | -$306.93 | 5.43% |
| Dev, last 72 bars cold | -$135.17 | 1.35% | 29 | -$306.93 | 5.43% |

The bot beats buy-and-hold in every dev sub-window with roughly half
the drawdown. As an anti-overfit check the dev prices were also
mirrored into a synthetic broad uptrend: over the warm-up+72h variant
the bot made +$77.45 (max DD 1.98%, 32 trades) against buy-and-hold's
+$197.25 — it participates, but deliberately not at full beta, which
is the price of the drawdown brake and regime gate if the final window
rips straight up. Parameters were chosen as the robust compromise
across these windows, not the dev-window optimum. Two runs of the full
dev replay produce byte-identical action logs
(sha256 `09d916001ef096142a2ca5f0c85e7c28eaf410a31631269593db71b292b2c77a`).

## Run

The grader runs:

```
python3 -P -s main.py
```

speaking `agent-fun/bars-replay/v1` on stdin/stdout. `vendor/makefun_bars.py`
is the official SDK shim, vendored verbatim per its docstring (the `-P`
flag keeps the script directory off `sys.path`, so `main.py` inserts
`vendor/` itself). Pure standard library; no network, no clock, no
environment reads, no randomness — two runs produce byte-identical
action logs.

Backtest against a kit dataset directory:

```
python3 tools/backtest.py <kit-dir>/dataset
```

## License

MIT, see `LICENSE`. The vendored SDK shim remains under its original
terms as distributed with the competition kit.
