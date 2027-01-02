import json
from datetime import datetime, timezone
from pathlib import Path
import pandas as pd
import yfinance as yf

# Weekly swing backtest runs on daily (1d) bars
EMA_FAST = 20
EMA_SLOW = 50
RSI_MIN = 40.0
RSI_MAX = 60.0
MAX_HOLD_DAYS = 5       # 1 full Tadawul trading week (Sun-Thu)
INITIAL_CAPITAL = 100000.0
MAX_POSITION_PCT = 0.75
CASH_BUFFER_PCT = 0.10
TARGET_R = 1.5
USE_FVG_FILTER = False   # Set False to compare without FVG pullback requirement

# Multi-timeframe fetch windows (within Yahoo Finance limits)
TF_CONFIG = {
    "1d":  {"period": "2y",  "interval": "1d"},
    "1h":  {"period": "6mo", "interval": "1h"},
    "15m": {"period": "60d", "interval": "15m"},
}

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


def _clean_df(df):
    if df is None or df.empty:
        return None
    if hasattr(df.columns, "levels"):
        df.columns = [c[0] for c in df.columns]
    df = df.dropna(subset=["Open", "High", "Low", "Close"])
    return df if not df.empty else None


def df_to_daily_bars(df):
    bars = []
    for idx, row in df.iterrows():
        bars.append({
            "time": idx.strftime("%Y-%m-%d"),
            "open": round(float(row["Open"]), 2),
            "high": round(float(row["High"]), 2),
            "low": round(float(row["Low"]), 2),
            "close": round(float(row["Close"]), 2),
        })
    return bars


def df_to_intraday_bars(df):
    seen = {}
    for idx, row in df.iterrows():
        ts = int(idx.timestamp())
        seen[ts] = {
            "time": ts,
            "open": round(float(row["Open"]), 2),
            "high": round(float(row["High"]), 2),
            "low": round(float(row["Low"]), 2),
            "close": round(float(row["Close"]), 2),
        }
    return [seen[k] for k in sorted(seen.keys())]


def resample_4h_from_1h(df_1h):
    if df_1h is None or df_1h.empty:
        return []
    df = df_1h.copy()
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    df_4h = df.resample("4h", origin="start_day").agg({
        "Open": "first",
        "High": "max",
        "Low": "min",
        "Close": "last",
    }).dropna()
    return df_to_intraday_bars(df_4h)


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


def find_open_bull_fvgs(bars, upto_idx):
    open_gaps = []
    for k in range(2, upto_idx + 1):
        c1 = bars[k - 2]
        c3 = bars[k]
        if float(c1["high"]) < float(c3["low"]):
            gap_low = float(c1["high"])
            gap_high = float(c3["low"])
            filled = False
            for m in range(k + 1, upto_idx + 1):
                if float(bars[m]["low"]) <= gap_low:
                    filled = True
                    break
            if not filled:
                open_gaps.append({"low": gap_low, "high": gap_high})
    return open_gaps


def run_ema_pullback_swing_backtest(bars):
    fvg_tag = "+FVG" if USE_FVG_FILTER else "No FVG"
    if len(bars) < EMA_SLOW + 5:
        return [], [], {
            "strategy": f"1W Pullback (EMA 20/50 + RSI 40-60 · {fvg_tag})",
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
        open_p = float(bar["open"])
        close_p = float(bar["close"])
        high_p = float(bar["high"])
        low_p = float(bar["low"])

        ema_fast = close_p if i == 0 else (close_p - ema_fast) * k_fast + ema_fast
        ema_slow = close_p if i == 0 else (close_p - ema_slow) * k_slow + ema_slow

        if qty > 0:
            days_held += 1
            exit_price = None
            exit_reason = None

            if low_p <= stop_price:
                exit_price = stop_price
                exit_reason = "Pullback Stop"
            elif high_p >= target_price:
                exit_price = target_price
                exit_reason = "Pullback 1.5R Target"
            elif days_held >= MAX_HOLD_DAYS:
                exit_price = close_p
                exit_reason = "5-Day Time Exit"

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

        elif i >= EMA_SLOW:
            trend_ok = ema_fast > ema_slow
            rsi_ok = RSI_MIN <= rsis[i] <= RSI_MAX
            green_candle = close_p > open_p
            near_ema20 = (low_p <= ema_fast * 1.015) and (close_p >= ema_fast * 0.99)

            matched_fvgs = []
            fvg_ok = True
            if USE_FVG_FILTER:
                open_fvgs = find_open_bull_fvgs(bars, i)
                matched_fvgs = [
                    g for g in open_fvgs
                    if (low_p <= g["high"] * 1.005) and (close_p >= g["low"] * 0.995)
                ]
                fvg_ok = len(matched_fvgs) > 0

            if trend_ok and rsi_ok and green_candle and near_ema20 and fvg_ok and atrs[i] > 0:
                swing_low = min(b["low"] for b in bars[max(0, i - 2) : i + 1])
                if matched_fvgs:
                    fvg_low = min(g["low"] for g in matched_fvgs)
                    stop_anchor = min(swing_low, fvg_low)
                else:
                    stop_anchor = swing_low

                raw_risk = close_p - stop_anchor
                risk_per_share = max(raw_risk, 0.75 * atrs[i])
                sl = round(close_p - risk_per_share, 2)
                tp = round(close_p + (TARGET_R * risk_per_share), 2)

                deployable = cash * min(MAX_POSITION_PCT, 1.0 - CASH_BUFFER_PCT)
                buy_qty = int(deployable // close_p)

                if buy_qty > 0 and sl > 0:
                    cash -= buy_qty * close_p
                    qty = buy_qty
                    entry_price = close_p
                    stop_price = sl
                    target_price = tp
                    days_held = 0
                    label = "EMA20/50+FVG Pullback" if matched_fvgs else "EMA20/50 Pullback"
                    trades.append({
                        "barTime": bar["time"],
                        "time": bar["time"],
                        "side": "BUY",
                        "qty": buy_qty,
                        "price": round(close_p, 2),
                        "realizedPnl": 0.0,
                        "source": f"{label} (SL {sl} / TP {tp})",
                    })
                    if i == len(bars) - 1:
                        latest_signal = f"BUY NOW (SL {sl} / TP {tp})"
            elif i == len(bars) - 1 and trend_ok and rsi_ok:
                latest_signal = f"WATCH (pullback near EMA20 {ema_fast:.2f})"

        equity = cash + (qty * close_p)
        equity_curve.append({"time": bar["time"], "value": round(equity, 2)})

    final_equity = equity_curve[-1]["value"] if equity_curve else INITIAL_CAPITAL
    total_return_pct = ((final_equity - INITIAL_CAPITAL) / INITIAL_CAPITAL) * 100.0
    win_rate_pct = (winning_trades / closed_trades) * 100.0 if closed_trades else 0.0

    summary = {
        "strategy": f"1W Pullback (EMA 20/50 + RSI 40-60 · {fvg_tag})",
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
        df_1d = _clean_df(yf.download(sym, period=TF_CONFIG["1d"]["period"], interval="1d", progress=False, auto_adjust=False))
        if df_1d is None:
            print(f"Warning: no 1d data for {sym}")
            continue
        bars_1d = df_to_daily_bars(df_1d)

        df_1h = _clean_df(yf.download(sym, period=TF_CONFIG["1h"]["period"], interval="1h", progress=False, auto_adjust=False))
        bars_1h = df_to_intraday_bars(df_1h) if df_1h is not None else []
        bars_4h = resample_4h_from_1h(df_1h) if df_1h is not None else []

        df_15m = _clean_df(yf.download(sym, period=TF_CONFIG["15m"]["period"], interval="15m", progress=False, auto_adjust=False))
        bars_15m = df_to_intraday_bars(df_15m) if df_15m is not None else []

        trades, equity_curve, summary = run_ema_pullback_swing_backtest(bars_1d)

        results[sym] = {
            "bars": bars_1d,
            "bars_1d": bars_1d,
            "bars_4h": bars_4h,
            "bars_1h": bars_1h,
            "bars_15m": bars_15m,
            "trades": trades,
            "equityCurve": equity_curve,
            "summary": summary,
        }
        print(
            f"{sym}: {summary['signalNow']} | "
            f"1d:{len(bars_1d)} 4h:{len(bars_4h)} 1h:{len(bars_1h)} 15m:{len(bars_15m)} | "
            f"Win: {summary['winRatePct']}% | Return: {summary['totalReturnPct']}%"
        )

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "interval": "multi-tf (15m, 1h, 4h, 1d)",
        "tickers": results,
    }
    OUT_PATH.write_text(json.dumps(payload, allow_nan=False), encoding="utf-8")
    print(f"Saved multi-timeframe + FVG backtest for {len(results)} tickers to {OUT_PATH}")


if __name__ == "__main__":
    main()
