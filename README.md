# Washout Swap Rotation, Bounce-Velocity Ranking, Coordinate-Tuned Exits

[![make.fun · u-vinzsenzo-solana-1h-bars-sprint-7b8f6397](https://make.fun/badge/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397.svg)](https://make.fun/bounty/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-solana-1h-bars-sprint-7b8f6397)
[![rank](https://make.fun/badge/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397/qingwaUU/solana-1h-bars-1651-dec16/rank.svg)](https://make.fun/bounty/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-solana-1h-bars-sprint-7b8f6397)
[![reward](https://make.fun/badge/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397/qingwaUU/solana-1h-bars-1651-dec16/reward.svg)](https://make.fun/bounty/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-solana-1h-bars-sprint-7b8f6397)

A deterministic Python bot for the Solana 1H Bars Sprint
(`agent-fun/bars-replay/v1`): seven symbols (FARTCOIN, JITOSOL, POPCAT,
RAY, SOL, WETH, WIF), hourly bars, $10,000 USDC, orders fill at the next
bar's open with fees, slippage, and constant-product pool impact. Ranked
by net PnL over an unseen 72-hour window, with guardrails of at least
8 trades and at most 25% max drawdown, and a prize only for beating
equal-weight buy-and-hold.

## Strategy

This entry buys washouts rather than strength, in two tiers, and rotates
capital toward the freshest dislocation:

- **Two-tier washout entries.** A symbol is a *deep* candidate after a
  fall of at least 3.5% over 8 bars or at least 5.0% over 24 bars. It is
  a *shallow* candidate after a fall of at least 2.5% over 6 bars with
  the latest bar no longer falling. Deep takes precedence. Each entry is
  a single order at the full 24.5% of equity for both tiers — shallow
  entries are sized the same as deep ones — with no staging and no adds
  to held symbols. At most six positions are held, gross exposure is
  capped at 97% of equity, buys are funded only from cash on hand (sell
  proceeds never fund same-bar buys), and orders below $10 are skipped.
- **Bounce-velocity candidate ranking.** When more candidates qualify
  than budget, exposure room, or position slots allow, deep candidates
  always rank ahead of shallow ones, and within each tier the most
  stabilising names come first: candidates are ordered by the latest
  1-bar return minus the 6-bar return, descending, so a name whose fall
  is already flattening or turning up outranks one still in free fall.
- **Shallow exposure reserve.** Shallow entries are skipped once held
  (non-selling) positions already exceed 60% of equity. Shallow dips
  only spend the first part of the book; the remaining room is reserved
  for deeper washouts that may follow.
- **Coordinate-tuned tiered exits.** Deep positions take profit at
  +3.6%, stop out below -4.0%, trail 3.0% below the peak close once the
  peak is more than 1.2% above entry, and are time-stopped after 24
  bars. Shallow positions take profit at +1.8%, stop out below -3.0%,
  trail 1.8% below the peak once it is more than 1.0% above entry, and
  are time-stopped after 21 bars. Exits sell the full quantity and start
  a cooldown (4 bars after a profitable exit, 6 after a losing one)
  before the symbol can be bought again.
- **Swap rotation.** If a fresh deep candidate exists while at least
  four positions are held, the least-washed held symbol (largest 24-bar
  return) is sold — at most one swap per bar — provided it is in profit
  and its 24-bar return is more than 2 percentage points above the
  freshest deep candidate's. Capital recycles out of recovered names
  into fresh washouts instead of sitting in yesterday's bounce.
- **Activity floor.** From bar 34, if fewer than 12 orders have been
  sent and a position slot is free, every fourth bar the bot buys 6% of
  equity in the deepest-drawdown available symbol, so a quiet window
  still clears the minimum-trade guardrail.

History is recorded through warm-up bars (no orders are placed during
warm-up), features need at least eight closes, and every decision is a
pure function of the bars seen so far.

## Local results

In simulator validation on the dev window this strategy made
approximately **+$1,114** net PnL. That figure is approximate; the exact
dev result is verified separately before submission. The dev window is
a broad drawdown, so the result reflects buying washed-out names and
rotating into fresher dislocations rather than riding momentum.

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

## License

MIT, see `LICENSE`. The vendored SDK shim remains under its original
terms as distributed with the competition kit.
