import json
from datetime import datetime, timezone
from pathlib import Path
import yfinance as yf

# Loads your existing watchlist automatically if present
def load_tickers():
    wl = Path("tadawul_watchlist.json")
    if wl.exists():
        data = json.loads(wl.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [x["symbol"] if isinstance(x, dict) else x for x in data]
        if isinstance(data, dict) and "tickers" in data:
            return list(data["tickers"])
    return ["4250.SR", "2222.SR", "2320.SR", "4030.SR", "1180.SR"]

def main():
    tickers = load_tickers()
    results = {}

    for sym in tickers:
        df = yf.download(sym, period="1y", interval="1d", progress=False, auto_adjust=False)
        if df is None or df.empty:
            continue

        # Handle MultiIndex columns from newer yfinance versions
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

        results[sym] = {
            "bars": bars,
            "trades": [],  # Plug trader-ema-signal backtest trades here next
        }

    out = Path("data/backtest_results.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "tickers": results,
    }
    out.write_text(json.dumps(payload, indent=2, allow_nan=False), encoding="utf-8")
    print(f"Saved 1y history for {len(results)} tickers to {out}")

if __name__ == "__main__":
    main()
