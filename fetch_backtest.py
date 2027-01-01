import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import yfinance as yf

# Set to ("5m", "60d") for exact 10:00-10:15 AST opening range,
# or ("1h", "1y") for a full 1-year backtest approximation.
INTERVAL = "1h"
PERIOD = "1y"

EMA_FAST = 9
EMA_SLOW = 21
INITIAL_CAPITAL = 100000.0
MAX_POSITION_PCT = 0.75   # 75% max position size
CASH_BUFFER_PCT = 0.10    # 10% cash buffer
TARGET_R = 2.0            # 2R target
AST = ZoneInfo("Asia/Riyadh")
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

    return cleaned or ["2222.SR", "2010.SR", "2320.SR", "4250.SR", "1180.SR"]


def run_combined_day_trader_backtest(bars, interval=INTERVAL):
    """
    Combined Day-Trader Flow:
    1. Opening Range (first 15m on 5m bars, or first bar on 1h bars)
    2. Entry only if: close > OR high AND EMA 9 > EMA 21 AND before 14:30 AST
    3. Stop = OR midpoint, Target = 2R, Position capped at 75% with 10% cash buffer
    4. Flat by end of session (no overnight holds)
    """
    if len(bars) < EMA_SLOW + 2:
        return [], [], {
            "strategy": "ORB + EMA 9/21",
            "tradeCount": 0,
            "closedTrades": 0,
            "winRatePct": 0.0,
            "finalEquity": round(INITIAL_CAPITAL, 2),
            "totalReturnPct": 0.0,
        }

    k_fast = 2.0 / (EMA_FAST + 1.0)
    k_slow = 2.0 / (EMA_SLOW + 1.0)
    ema_fast = bars[0]["close"]
    ema_slow = bars[0]["close"]

    # Group bars by local Riyadh session date
    sessions = defaultdict(list)
    ema_map = {}
    for i, bar in enumerate(bars):
        price = float(bar["close"])
        ema_fast = price if i == 0 else (price - ema_fast) * k_fast + ema_fast
        ema_slow = price if i == 0 else (price - ema_slow) * k_slow + ema_slow
        ema_map[bar["time"]] = (ema_fast, ema_slow)

        dt_ast = datetime.fromtimestamp(bar["time"], tz=AST)
        sessions[dt_ast.strftime("%Y-%m-%d")].append((bar, dt_ast))

    cash = float(INITIAL_CAPITAL)
    trades = []
    equity_curve = []
    closed_trades = 0
    winning_trades = 0

    for _, session_bars in sorted(sessions.items()):
        if len(session_bars) < 2:
            for b, _ in session_bars:
                equity_curve.append({"time": b["time"], "value": round(cash, 2)})
            continue

        # Define opening range bars (first 15m for 5m data, first bar for 1h data)
        if interval == "5m":
            or_bars = [b for b, dt in session_bars if (dt.hour == 10 and dt.minute < 15)]
            if not or_bars:
                or_bars = [session_bars[0][0]]
        else:
            or_bars = [session_bars[0][0]]

        or_high = max(b["high"] for b in or_bars)
        or_low = min(b["low"] for b in or_bars)
        or_mid = (or_high + or_low) / 2.0
        or_end_time = or_bars[-1]["time"]

        qty = 0
        entry_price = 0.0
        stop_price = 0.0
        target_price = 0.0
        entered_today = False

        for idx, (bar, dt_ast) in enumerate(session_bars):
            is_last_bar = idx == len(session_bars) - 1
            ef, es = ema_map[bar["time"]]
            close_p = float(bar["close"])
            low_p = float(bar["low"])
            high_p = float(bar["high"])

            # Check exits first if in a trade
            if qty > 0:
                exit_price = None
                exit_reason = None

                if low_p <= stop_price:
                    exit_price = stop_price
                    exit_reason = "ORB+EMA Stop"
                elif high_p >= target_price:
                    exit_price = target_price
                    exit_reason = "ORB+EMA 2R Target"
                elif is_last_bar or (dt_ast.hour == 14 and dt_ast.minute >= 55):
                    exit_price = close_p
                    exit_reason = "ORB+EMA Flat-by Close"

                if exit_price is not None:
                    proceeds = qty * exit_price
                    realized = (exit_price - entry_price) * qty
                    cash += proceeds
                    closed_trades += 1
                    if realized > 0:
                        winning_trades += 1
                    trades.append({
                        "barTime": bar["time"],
                        "time": dt_ast.strftime("%Y-%m-%d %H:%M"),
                        "side": "SELL",
                        "qty": qty,
                        "price": round(exit_price, 2),
                        "realizedPnl": round(realized, 2),
                        "source": exit_reason,
                    })
                    qty = 0

            # Check entry if flat and opening range is complete
            elif (
                not entered_today
                and bar["time"] > or_end_time
                and not is_last_bar
                and (dt_ast.hour < 14 or (dt_ast.hour == 14 and dt_ast.minute < 30))
            ):
                # Combined Gate: Close > OR High AND EMA 9 > EMA 21
                if close_p > or_high and ef > es and close_p > or_mid:
                    risk_per_share = close_p - or_mid
                    deployable_cash = cash * min(MAX_POSITION_PCT, 1.0 - CASH_BUFFER_PCT)
                    buy_qty = int(deployable_cash // close_p)

                    if buy_qty > 0 and risk_per_share > 0:
                        cost = buy_qty * close_p
                        cash -= cost
                        qty = buy_qty
                        entry_price = close_p
                        stop_price = round(or_mid, 2)
                        target_price = round(close_p + (TARGET_R * risk_per_share), 2)
                        entered_today = True

                        trades.append({
                            "barTime": bar["time"],
                            "time": dt_ast.strftime("%Y-%m-%d %H:%M"),
                            "side": "BUY",
                            "qty": buy_qty,
                            "price": round(close_p, 2),
                            "realizedPnl": 0.0,
                            "source": f"ORB+EMA (SL {stop_price} / TP {target_price})",
                        })

            equity = cash + (qty * close_p)
            equity_curve.append({"time": bar["time"], "value": round(equity, 2)})

    final_equity = equity_curve[-1]["value"] if equity_curve else INITIAL_CAPITAL
    total_return_pct = ((final_equity - INITIAL_CAPITAL) / INITIAL_CAPITAL) * 100.0
    win_rate_pct = (winning_trades / closed_trades) * 100.0 if closed_trades else 0.0

    summary = {
        "strategy": "ORB + EMA 9/21 Flow",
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
        trades, equity_curve, summary = run_combined_day_trader_backtest(bars, interval=INTERVAL)

        results[sym] = {
            "bars": bars,
            "trades": trades,
            "equityCurve": equity_curve,
            "summary": summary,
        }
        print(
            f"Loaded {len(bars)} {INTERVAL} bars for {sym} | "
            f"{summary['tradeCount']} trades | Win: {summary['winRatePct']}% | "
            f"Return: {summary['totalReturnPct']}%"
        )

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "interval": INTERVAL,
        "tickers": results,
    }
    OUT_PATH.write_text(json.dumps(payload, allow_nan=False), encoding="utf-8")
    print(f"Saved combined ORB + EMA 9/21 backtest for {len(results)} tickers to {OUT_PATH}")


if __name__ == "__main__":
    main()
