# Solana Hourly Momentum Rotation

[![make.fun](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![rank](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/agitdut/solana-hourly-momentum-rotation/rank.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![reward](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/agitdut/solana-hourly-momentum-rotation/reward.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)

A paper-trading bot for hourly Solana bars: it ranks seven Solana assets
(FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF) by volatility-adjusted
momentum and holds only the leaders, sitting in cash when nothing trends.

## How it trades

- **Score.** Each asset's log return over 6h, 12h and 24h lookbacks is
  blended (25/35/40) and divided by its hourly volatility scaled to a 12h
  horizon, so a quiet steady climb outranks a violent coin flip with the
  same raw return.
- **Filter.** A name is holdable only with a clearly positive score and a
  price above its 24h exponential average.
- **Book.** The best three names are held with weights proportional to
  score, capped at 24% of equity each. Exposure scales with breadth: when
  few assets trend up, most of the book stays in cash instead of diluting
  into laggards the way an equal-weight portfolio does.
- **Risk exits.** A position worth under 94% of its cost is sold outright,
  checked every bar; a position up 20% and above its cap is trimmed back.
- **Cadence.** Rotation is re-decided every six hours, with a 2.5%-of-equity
  hysteresis band, so weight drift and ranking noise do not churn fees.
  Sells are decided before buys, since a sell's proceeds cannot fund a buy
  in the same reply. Order slippage bounds account for modelled pool-depth
  price impact.
- **Guardrail.** If a flat tape gives the rotation almost nothing to do,
  small round trips in the deepest pool keep the trade count safely over
  the minimum without moving the book.

## Run

The bot speaks the `agent-fun/bars-replay/v1` line protocol on stdin/stdout
(hello, then one batch of hourly bars per line, one orders reply per batch):

```sh
python3 main.py
```

Standard library only (the vendored `vendor/makefun_bars.py` shim ships in
this repository), no network, no wallet, no real money — paper orders
against replayed bars only. Fully deterministic: no clock, no environment,
no randomness, symbols always iterated in sorted order, so two runs over
the same bars produce byte-identical replies.
