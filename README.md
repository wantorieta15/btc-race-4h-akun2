# Race a BTC trading bot live for 4 hours

[![Race a BTC trading bot live for 4 hours](https://make.fun/badge/btc-race-4h-20261129-1500.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500)
[![Rank](https://make.fun/badge/btc-race-4h-20261129-1500/wantorieta15/btc-race-4h-akun2/rank.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500)
[![Reward](https://make.fun/badge/btc-race-4h-20261129-1500/wantorieta15/btc-race-4h-akun2/reward.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500)

A bot that trades Coinbase Wrapped BTC (cbBTC) against USDC on 1-minute
bars, long only, no leverage, starting from $1,000 of paper money.
Standard library only, deterministic, speaks `agent-fun/bars-replay/v1`
(NDJSON on stdin/stdout) with the protocol handled inline in `main.py` —
no vendored shim, no dependencies.

## Strategy: laddered RSI dip-buy with a trend gate

Per bar (closes in USD):

- **RSI(14)**, Wilder smoothing, seeded with the simple average of the
  first 14 gains/losses
- **MA(90)** = mean of the 90 closes before the current bar

Entries (at most one open position):

- **Dip buy:** RSI(14) < 52 while the close is above MA(90) — the trend
  gate keeps the bot out of sustained downtrends, where dip-buying bled
  money in backtests. One order per reply, 100 USDC per bar, until the
  position reaches 1,000 USDC (10 legs). Small legs keep the per-fill
  price impact near 2 bps instead of ~16 bps for a single 1,000 USDC
  order.
- **Exit:** sell the position back out one 100 USDC leg per bar when the
  close is +120 bps above the average fill price, or −60 bps below it,
  or after holding 60 bars. The last leg sells everything left.
- Max slippage 100 bps on every order.

Why not the obvious mean-reversion scalper (RSI < 35, +50 bps target)?
It was tested first and failed: about −$1.37 on the dev window with
only 30 trades in 1,440 bars (5 per 240-bar race window), far below the
20-trade race guardrail. The 1-minute returns here are slightly
momentum-like (lag-1 autocorrelation +0.093), so a deep-dip rule rarely
fires and rarely pays. The trend-gated ladder trades far more often
and survives the crash chunk that kills pure dip-buyers.

## Dev-window results

Local replay of the kit's frozen 24-hour dev window (1,440 bars),
implementing the kit's fill math exactly (validated to the micro-USDC
against the kit grader on buy-and-hold):

- Net PnL **+$4.56 (+0.46%)** — gate requires > $0
- **156 filled trades (26.0 per 240-bar race window)** — guardrail
  requires ≥ 20 per 240 bars; 5 of 6 chunks clear it on their own
- Max drawdown **1.96%** — guardrail requires ≤ 25%
- 8 round trips; per-chunk PnL −1.47, −0.13, −4.93, −1.87, −2.89, +14.67

Kit baselines for comparison: buy-and-hold +$6.39 (1 trade),
momentum +$6.06 (1 trade), ema-cross −$91.37, rsi-bollinger −$41.12.

## Run

```bash
python3 -P -s main.py
```

The harness sends `hello`, one `batch` per minute and `done` on stdin;
the bot replies once per batch. No clock, no randomness, no network,
no files outside the repository — two runs produce byte-identical
action logs.
