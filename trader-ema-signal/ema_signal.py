#!/usr/bin/env python3
"""EMA Buy/Sell Signal for trader-ema-signal: a Python port of the Pine Script
"Buy/Sell Signal by Bony" (Script Copyright (c) Bony Mathew 2019-Present, as
published on TradingView). Standard library only. Read-only: it prints a
signal, it never places an order.

    python3 ema_signal.py check SPY                 # daily bars, last closed bar
    python3 ema_signal.py check SPY --ema1 5 --ema2 21
    python3 ema_signal.py check SPY --offline SPY.json   # saved Yahoo chart JSON
    python3 ema_signal.py history SPY --days 750    # every signal in the window

Rule (same as the Pine script):
  avg   = (open + high + low + close) / 4 for each bar
  ema1  = EMA(close, ema1 length), ema2 = EMA(close, ema2 length)
  SELL  when ema1 > avg, ema2 > avg and ema2 > ema1, AND ema2 crosses above ema1
  BUY   when ema1 < avg, ema2 < avg and ema2 < ema1, AND ema2 crosses below ema1

The Pine script's "Sell" and "Buy" labels are kept. The repo's skills are long
only, so SELL means "exit or stay out", not "short".

EMA seeding follows Pine's ta.ema: the first value is the simple average of the
first `length` closes, then alpha = 2 / (length + 1).

Data: Yahoo's free chart JSON (unofficial, can lag). Daily bars, 2 years by default
so the EMAs have time to settle. --offline PATH reads a saved chart JSON
(.json or .json.gz).

Exit codes: check 0 = a signal on the last closed bar, 1 = no signal or an error.
history 0 always (unless an error).
"""

import argparse
import datetime
import gzip
import json
import os
import sys
import urllib.error
import urllib.request

UA = "Mozilla/5.0 (trader-ema-signal)"
YAHOO = "https://query2.finance.yahoo.com/v8/finance/chart/{sym}?range={rng}&interval=1d"
YAHOO_FALLBACK = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range={rng}&interval=1d"


def load_chart(sym, rng="2y", offline=None):
    """Return a list of bars: dicts with time (epoch), open, high, low, close."""
    if offline:
        opener = gzip.open if offline.endswith(".gz") else open
        with opener(offline, "rt", encoding="utf-8") as f:
            data = json.load(f)
    else:
        data = None
        for url in (YAHOO, YAHOO_FALLBACK):
            try:
                req = urllib.request.Request(url.format(sym=sym, rng=rng), headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=20) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as e:
                if e.code not in (429,) and e.code < 500:
                    raise
            except urllib.error.URLError:
                continue
        if data is None:
            raise RuntimeError("Yahoo did not answer for %s" % sym)

    result = data["chart"]["result"][0]
    times = result.get("timestamp") or []
    quote = result["indicators"]["quote"][0]
    bars = []
    for i, t in enumerate(times):
        o, h, l, c = (quote.get(k, [None] * len(times))[i] for k in ("open", "high", "low", "close"))
        if None in (o, h, l, c):
            continue  # Yahoo leaves gaps as nulls; skip them as the chart does
        bars.append({"time": t, "open": o, "high": h, "low": l, "close": c})
    return bars


def ema_series(values, length):
    """Pine-style EMA: seeded with the SMA of the first `length` values."""
    out = [None] * len(values)
    if len(values) < length:
        return out
    alpha = 2.0 / (length + 1)
    prev = sum(values[:length]) / length
    out[length - 1] = prev
    for i in range(length, len(values)):
        prev = alpha * values[i] + (1 - alpha) * prev
        out[i] = prev
    return out


def signals(bars, ema1_len=5, ema2_len=21):
    """Return a list, one per bar, of None, 'BUY' or 'SELL' (Pine logic, bar by bar)."""
    closes = [b["close"] for b in bars]
    avg = [(b["open"] + b["high"] + b["low"] + b["close"]) / 4.0 for b in bars]
    e1 = ema_series(closes, ema1_len)
    e2 = ema_series(closes, ema2_len)
    sig = [None] * len(bars)
    for i in range(1, len(bars)):
        if None in (e1[i], e2[i], e1[i - 1], e2[i - 1]):
            continue
        sell_state = e1[i] > avg[i] and e2[i] > avg[i] and e2[i] > e1[i]
        buy_state = e1[i] < avg[i] and e2[i] < avg[i] and e2[i] < e1[i]
        cross_up = e2[i] > e1[i] and e2[i - 1] <= e1[i - 1]      # ta.crossover(ema2, ema1)
        cross_down = e2[i] < e1[i] and e2[i - 1] >= e1[i - 1]    # ta.crossunder(ema2, ema1)
        if sell_state and cross_up:
            sig[i] = "SELL"
        elif buy_state and cross_down:
            sig[i] = "BUY"
    return sig, e1, e2, avg


def fmt_day(epoch):
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).strftime("%Y-%m-%d")


def cmd_check(args):
    bars = load_chart(args.symbol, args.range, args.offline)
    if len(bars) < max(args.ema1, args.ema2) + 2:
        print("Not enough bars (%d) for the EMAs." % len(bars))
        return 1
    sig, e1, e2, avg = signals(bars, args.ema1, args.ema2)
    i = len(bars) - 1
    last = bars[i]
    state = sig[i]
    print("%s  last closed bar %s  close %.2f" % (args.symbol.upper(), fmt_day(last["time"]), last["close"]))
    print("EMA%d %.2f   EMA%d %.2f   bar average %.2f" % (args.ema1, e1[i], args.ema2, e2[i], avg[i]))
    if state == "BUY":
        print("BUY signal on this bar: EMA%d crossed below EMA%d while both sat under the bar average." % (args.ema2, args.ema1))
    elif state == "SELL":
        print("SELL signal on this bar: EMA%d crossed above EMA%d while both sat over the bar average." % (args.ema2, args.ema1))
    else:
        print("No signal on the last closed bar.")
    print("Signals are information, not orders. Nothing was placed.")
    return 0 if state else 1


def cmd_history(args):
    bars = load_chart(args.symbol, args.range, args.offline)
    sig, _, _, _ = signals(bars, args.ema1, args.ema2)
    hits = [(fmt_day(b["time"]), s, b["close"]) for b, s in zip(bars, sig) if s]
    if args.days:
        hits = hits[-args.days:]
    if not hits:
        print("No signals in the window.")
        return 0
    for day, s, close in hits:
        print("%s  %-4s  close %.2f" % (day, s, close))
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(description="EMA Buy/Sell signal (Pine port)")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("check", "history"):
        sp = sub.add_parser(name)
        sp.add_argument("symbol")
        sp.add_argument("--ema1", type=int, default=5, help="1st EMA length (default 5)")
        sp.add_argument("--ema2", type=int, default=21, help="2nd EMA length (default 21)")
        sp.add_argument("--range", default="2y", help="Yahoo range (default 2y)")
        sp.add_argument("--offline", help="saved Yahoo chart JSON (.json or .json.gz) instead of the network")
        if name == "history":
            sp.add_argument("--days", type=int, default=0, help="only the last N signals (0 = all)")
    args = p.parse_args(argv)
    if not (1 <= args.ema1 and 1 <= args.ema2):
        p.error("EMA lengths must be positive")
    if args.cmd == "check":
        return cmd_check(args)
    return cmd_history(args)


if __name__ == "__main__":
    sys.exit(main())
