---
name: trader-ema-signal
description: >-
  EMA Buy/Sell Signal. A Python port of the "Buy/Sell Signal by Bony" Pine
  Script: two EMAs (5 and 21 by default) crossing while both sit on the same
  side of the bar's average price (open, high, low and close averaged). Reads
  free daily Yahoo bars, says BUY, SELL or no signal on the last closed bar,
  and lists past signals. Read-only: it never places an order. Use when the
  user says "EMA signal", "buy sell signal", "Bony indicator", "EMA crossover",
  "is it a buy", "is it a sell", "index signal", or pastes the Pine Script.
argument-hint: "[SYMBOL] [--ema1 5] [--ema2 21] [--offline FILE]"
---

# trader-ema-signal

A long-term, index-investing signal. It looks at daily bars only. It tells you
when the short EMA and the long EMA cross while both sit on the same side of
the bar's average price, and names the result BUY or SELL. It never buys or
sells anything.

Source: the Pine Script "Buy/Sell Signal by Bony" (Script Copyright (c) Bony
Mathew 2019-Present). This is a Python port of its logic. The Pine Script
describes itself as keeping you out of the emotions, which is the only claim
this skill makes for it. It is not a promise of profit.

`${CLAUDE_SKILL_DIR}` below is this skill's folder (where this SKILL.md lives).

```bash
python3 "${CLAUDE_SKILL_DIR}/ema_signal.py" check SPY                   # last closed daily bar
python3 "${CLAUDE_SKILL_DIR}/ema_signal.py" check SPY --ema1 5 --ema2 21
python3 "${CLAUDE_SKILL_DIR}/ema_signal.py" check SPY --offline SPY.json
python3 "${CLAUDE_SKILL_DIR}/ema_signal.py" history SPY --days 20       # the last 20 signals
```

## The rule

- **Average price.** (open + high + low + close) / 4 for each bar.
- **EMAs.** EMA of the close, 5 bars and 21 bars by default. Seeded the way
  Pine seeds `ta.ema`: the first value is the simple average of the first N
  closes, then the usual smoothing.
- **SELL.** The 5 EMA and the 21 EMA are both above the bar's average, the
  21 EMA is above the 5 EMA, and the 21 EMA has just crossed above the 5 EMA.
- **BUY.** The reverse: both EMAs are below the average, the 21 EMA is below
  the 5 EMA, and the 21 EMA has just crossed below it.
- **Only the last closed bar counts** for `check`. Today's bar is not closed
  until the market shuts.

## Notes for the repo's long-only rule

The Pine Script labels a SELL and a BUY. The rest of this pack is long only,
so here SELL means "exit or stay out", never "short". Nothing here shorts.

## Data

Yahoo's free chart JSON, daily bars, two years by default so the EMAs have
settled. Unofficial, can lag, and gaps are skipped. `--offline` reads a saved
Yahoo chart file (`.json` or `.json.gz`).

## Rules

- Education and tooling, not financial advice. A signal is not a recommendation.
- Daily bars. A signal from a data lag or a half-day session can be wrong.
- Index funds and broad ETFs are what the Pine Script was written for. Single
  stocks can gap through the signal, so check the chart too.
- Paper trading by default across the pack. Going live is the user's own decision.

## What it never does

It never places an order, sizes a position, sets a stop, or calls
`/trader-broker`.
