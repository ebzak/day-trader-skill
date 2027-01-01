import json
from datetime import datetime, timezone
from pathlib import Path
import yfinance as yf

INTERVAL = "1d"
PERIOD = "2y"
EMA_FAST = 9
EMA_SLOW = 21
LOOKBACK_HIGH = 10      # Breakout above prior 10-day high
MAX_HOLD_DAYS = 5       # 1 full Tadawul trading week (Sun-Thu)
INITIAL_CAPITAL = 100000.0
MAX_POSITION_PCT = 0.75
CASH_BUFFER_PCT = 0.10
TARGET_R = 2.0
OUT_PATH = Path("data/backtest_results.json")


def normalize_sr_symbol(raw_sym: str) -> str:
    sym = str(raw_sym).strip().upper()
    if not sym:
        return ""
    return sym if sym.endswith(".SR") else f"{sym}.SR"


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

    return cleaned or ["2222.SR", "1120.SR", "2010.SR", "2320.SR", "4003.SR"]


def compute_rsi(closes, period=14):
    if len(closes) < period + 1:
        return [50.0] * len(closes)
    rsis = [50.0] * period
    gains, losses = [], []
    for i in range(1, period + 1):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    rs = avg_gain / avg_loss if avg_loss > 0 else 100.0
    rsis.append(100.0 - (100.0 / (1.0 + rs)))

    for i in range(period + 1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gain = max(diff, 0.0)
        loss = max(-diff, 0.0)
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
        rs = avg_gain / avg_loss if avg_loss > 0 else 100.0
        rsis.append(100.0 - (100.0 / (1.0 + rs)))
    return rsis


def compute_atr(bars, period=14):
    atrs = [0.0] * len(bars)
    trs = []
    for i in range(len(bars)):
        if i == 0:
            tr = bars[i]["high"] - bars[i]["low"]
        else:
            prev_c = bars[i - 1]["close"]
            tr = max(
                bars[i]["high"] - bars[i]["low"],
                abs(bars[i]["high"] - prev_c),
                abs(bars[i]["low"] - prev_c),
            )
        trs.append(tr)
        if i >= period - 1:
            atrs[i] = sum(trs[i - period + 1 : i + 1]) / period
        else:
            atrs[i] = sum(trs) / len(trs)
    return atrs


def run_weekly_swing_backtest(bars):
    if len(bars) < max(EMA_SLOW, LOOKBACK_HIGH) + 5:
        return [], [], {
            "strategy": "Weekly Swing (1W)",
            "tradeCount": 0,
            "closedTrades": 0,
            "winRatePct": 0.0,
            "finalEquity": round(INITIAL_CAPITAL, 2),
            "totalReturnPct": 0.0,
            "signalNow": "NO DATA",
        }

    closes = [b["close"] for b in bars]
    rsis = compute_rsi(closes, 14)
    atrs = compute_atr(bars, 14)

    k_fast = 2.0 / (EMA_FAST + 1.0)
    k_slow = 2.0 / (EMA_SLOW + 1.0)
    ema_fast = closes[0]
    ema_slow = closes[0]

    cash = float(INITIAL_CAPITAL)
    qty = 0
    entry_price = 0.0
    stop_price = 0.0
    target_price = 0.0
    days_held = 0

    trades = []
    equity_curve = []
    closed_trades = 0
    winning_trades = 0
    latest_signal = "WAIT"

    for i, bar in enumerate(bars):
        price = float(bar["close"])
        high_p = float(bar["high"])
        low_p = float(bar["low"])
        ema_fast = price if i == 0 else (price - ema_fast) * k_fast + ema_fast
        ema_slow = price if i == 0 else (price - ema_slow) * k_slow + ema_slow

        if qty > 0:
            days_held += 1
            exit_price = None
            exit_reason = None

            if low_p <= stop_price:
                exit_price = stop_price
                exit_reason = "Swing Stop"
            elif high_p >= target_price:
                exit_price = target_price
                exit_reason = "Swing 2R Target"
            elif days_held >= MAX_HOLD_DAYS:
                exit_price = price
                exit_reason = "1-Week Time Exit"

            if exit_price is not None:
                proceeds = qty * exit_price
                realized = (exit_price - entry_price) * qty
                cash += proceeds
                closed_trades += 1
                if realized > 0:
                    winning_trades += 1
                trades.append({
                    "barTime": bar["time"],
                    "time": bar["time"],
                    "side": "SELL",
                    "qty": qty,
                    "price": round(exit_price, 2),
                    "realizedPnl": round(realized, 2),
                    "source": exit_reason,
                })
                qty = 0
                days_held = 0

        elif i >= max(EMA_SLOW, LOOKBACK_HIGH):
            prior_high = max(b["high"] for b in bars[i - LOOKBACK_HIGH : i])
            rsi_ok = 50.0 <= rsis[i] <= 70.0
            trend_ok = ema_fast > ema_slow
            breakout_ok = price >= prior_high

            if trend_ok and breakout_ok and rsi_ok and atrs[i] > 0:
                risk_per_share = 1.5 * atrs[i]
                sl = round(price - risk_per_share, 2)
                tp = round(price + (TARGET_R * risk_per_share), 2)
                deployable = cash * min(MAX_POSITION_PCT, 1.0 - CASH_BUFFER_PCT)
                buy_qty = int(deployable // price)

                if buy_qty > 0 and sl > 0:
                    cash -= buy_qty * price
                    qty = buy_qty
                    entry_price = price
                    stop_price = sl
                    target_price = tp
                    days_held = 0
                    trades.append({
                        "barTime": bar["time"],
                        "time": bar["time"],
                        "side": "BUY",
                        "qty": buy_qty,
                        "price": round(price, 2),
                        "realizedPnl": 0.0,
                        "source": f"1W Swing (SL {sl} / TP {tp})",
                    })
                    if i == len(bars) - 1:
                        latest_signal = f"BUY NOW (SL {sl} / TP {tp})"
            elif i == len(bars) - 1 and trend_ok and rsi_ok:
                latest_signal = f"WATCH (near {prior_high:.2f})"

        equity = cash + (qty * price)
        equity_curve.append({"time": bar["time"], "value": round(equity, 2)})

    final_equity = equity_curve[-1]["value"] if equity_curve else INITIAL_CAPITAL
    total_return_pct = ((final_equity - INITIAL_CAPITAL) / INITIAL_CAPITAL) * 100.0
    win_rate_pct = (winning_trades / closed_trades) * 100.0 if closed_trades else 0.0

    summary = {
        "strategy": "Weekly Swing (1W EMA+RSI)",
        "tradeCount": len(trades),
        "closedTrades": closed_trades,
        "winRatePct": round(win_rate_pct, 2),
        "finalEquity": round(final_equity, 2),
        "totalReturnPct": round(total_return_pct, 2),
        "signalNow": latest_signal,
    }
    return trades, equity_curve, summary


def main():
    tickers = load_tickers()
    results = {}

    for sym in tickers:
        df = yf.download(sym, period=PERIOD, interval=INTERVAL, progress=False, auto_adjust=False)
        if df is None or df.empty:
            print(f"Warning: no {INTERVAL} data for {sym}")
            continue

        if hasattr(df.columns, "levels"):
            df.columns = [c[0] for c in df.columns]

        bars = []
        for idx, row in df.iterrows():
            bars.append({
                "time": idx.strftime("%Y-%m-%d"),
                "open": round(float(row["Open"]), 2),
                "high": round(float(row["High"]), 2),
                "low": round(float(row["Low"]), 2),
                "close": round(float(row["Close"]), 2),
            })

        trades, equity_curve, summary = run_weekly_swing_backtest(bars)
        results[sym] = {
            "bars": bars,
            "trades": trades,
            "equityCurve": equity_curve,
            "summary": summary,
        }
        print(
            f"{sym}: {summary['signalNow']} | "
            f"Win: {summary['winRatePct']}% | Return: {summary['totalReturnPct']}%"
        )

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "interval": INTERVAL,
        "tickers": results,
    }
    OUT_PATH.write_text(json.dumps(payload, allow_nan=False), encoding="utf-8")
    print(f"Saved Weekly Swing backtest for {len(results)} tickers to {OUT_PATH}")


if __name__ == "__main__":
    main()
