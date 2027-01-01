import json
from datetime import datetime, timezone
from pathlib import Path
import yfinance as yf

INTERVAL = "1h"
PERIOD = "1y"
EMA_FAST = 9
EMA_SLOW = 21
INITIAL_CAPITAL = 100000.0
OUT_PATH = Path("data/backtest_results.json")


def normalize_sr_symbol(raw_sym: str) -> str:
    sym = str(raw_sym).strip().upper()
    if not sym:
        return ""
    if not sym.endswith(".SR"):
        sym = f"{sym}.SR"
    return sym


def load_tickers():
    wl = Path("tadawul_watchlist.json")
    raw_items = []
    if wl.exists():
        data = json.loads(wl.read_text(encoding="utf-8"))
        if isinstance(data, list):
            for x in data:
                if isinstance(x, dict):
                    raw_items.append(x.get("symbol") or x.get("ticker") or x.get("code") or "")
                else:
                    raw_items.append(x)
        elif isinstance(data, dict) and "tickers" in data:
            raw_items = list(data["tickers"])

    cleaned = []
    for item in raw_items:
        s = normalize_sr_symbol(item)
        if s and s not in cleaned:
            cleaned.append(s)

    return cleaned or ["4250.SR", "2222.SR", "2320.SR", "4030.SR", "1180.SR"]


def run_ema_crossover_backtest(bars, fast_len=EMA_FAST, slow_len=EMA_SLOW, initial_cash=INITIAL_CAPITAL):
    """
    Long-only EMA crossover backtest.
    Buys when EMA(fast) crosses above EMA(slow).
    Sells when EMA(fast) crosses below EMA(slow).
    Returns: trades, equity_curve, summary
    """
    if len(bars) < slow_len + 2:
        return [], [], {
            "strategy": f"EMA {fast_len}/{slow_len}",
            "tradeCount": 0,
            "winRatePct": 0.0,
            "finalEquity": round(initial_cash, 2),
            "totalReturnPct": 0.0,
        }

    k_fast = 2.0 / (fast_len + 1.0)
    k_slow = 2.0 / (slow_len + 1.0)

    ema_fast = bars[0]["close"]
    ema_slow = bars[0]["close"]

    cash = float(initial_cash)
    qty = 0
    avg_cost = 0.0
    trades = []
    equity_curve = []
    closed_trades = 0
    winning_trades = 0

    for i, bar in enumerate(bars):
        price = float(bar["close"])
        prev_fast = ema_fast
        prev_slow = ema_slow

        ema_fast = (price - ema_fast) * k_fast + ema_fast
        ema_slow = (price - ema_slow) * k_slow + ema_slow

        if i >= slow_len:
            crossed_up = prev_fast <= prev_slow and ema_fast > ema_slow
            crossed_down = prev_fast >= prev_slow and ema_fast < ema_slow

            if crossed_up and qty == 0 and price > 0:
                buy_qty = int(cash // price)
                if buy_qty > 0:
                    cost = buy_qty * price
                    cash -= cost
                    qty = buy_qty
                    avg_cost = price
                    trades.append({
                        "barTime": bar["time"],
                        "time": datetime.fromtimestamp(bar["time"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M"),
                        "side": "BUY",
                        "qty": buy_qty,
                        "price": round(price, 2),
                        "realizedPnl": 0.0,
                        "source": f"EMA {fast_len}/{slow_len}",
                    })

            elif crossed_down and qty > 0:
                proceeds = qty * price
                realized = (price - avg_cost) * qty
                cash += proceeds
                closed_trades += 1
                if realized > 0:
                    winning_trades += 1
                trades.append({
                    "barTime": bar["time"],
                    "time": datetime.fromtimestamp(bar["time"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M"),
                    "side": "SELL",
                    "qty": qty,
                    "price": round(price, 2),
                    "realizedPnl": round(realized, 2),
                    "source": f"EMA {fast_len}/{slow_len}",
                })
                qty = 0
                avg_cost = 0.0

        equity = cash + (qty * price)
        equity_curve.append({
            "time": bar["time"],
            "value": round(equity, 2),
        })

    final_equity = equity_curve[-1]["value"] if equity_curve else initial_cash
    total_return_pct = ((final_equity - initial_cash) / initial_cash) * 100.0 if initial_cash else 0.0
    win_rate_pct = (winning_trades / closed_trades) * 100.0 if closed_trades else 0.0

    summary = {
        "strategy": f"EMA {fast_len}/{slow_len}",
        "tradeCount": len(trades),
        "closedTrades": closed_trades,
        "winRatePct": round(win_rate_pct, 2),
        "finalEquity": round(final_equity, 2),
        "totalReturnPct": round(total_return_pct, 2),
    }

    return trades, equity_curve, summary


def main():
    tickers = load_tickers()

    existing = {}
    if OUT_PATH.exists():
        try:
            existing = json.loads(OUT_PATH.read_text(encoding="utf-8")).get("tickers", {})
        except Exception:
            existing = {}

    results = {}

    for sym in tickers:
        df = yf.download(sym, period=PERIOD, interval=INTERVAL, progress=False, auto_adjust=False)
        if df is None or df.empty:
            print(f"Warning: no {INTERVAL} data returned for {sym}")
            continue

        if hasattr(df.columns, "levels"):
            df.columns = [c[0] for c in df.columns]

        merged = {}
        for b in existing.get(sym, {}).get("bars", []):
            if "time" in b:
                merged[b["time"]] = b

        for idx, row in df.iterrows():
            ts = int(idx.timestamp())
            merged[ts] = {
                "time": ts,
                "open": round(float(row["Open"]), 2),
                "high": round(float(row["High"]), 2),
                "low": round(float(row["Low"]), 2),
                "close": round(float(row["Close"]), 2),
            }

        bars = [merged[k] for k in sorted(merged.keys())]
        trades, equity_curve, summary = run_ema_crossover_backtest(bars)

        results[sym] = {
            "bars": bars,
            "trades": trades,
            "equityCurve": equity_curve,
            "summary": summary,
        }
        print(
            f"Loaded {len(bars)} {INTERVAL} bars for {sym} | "
            f"{summary['tradeCount']} trades | Return: {summary['totalReturnPct']}%"
        )

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "interval": INTERVAL,
        "tickers": results,
    }
    OUT_PATH.write_text(json.dumps(payload, allow_nan=False), encoding="utf-8")
    print(f"Saved {INTERVAL} bars + EMA backtest for {len(results)} tickers to {OUT_PATH}")


if __name__ == "__main__":
    main()
