import json
from datetime import datetime, timezone
from pathlib import Path
import yfinance as yf

INTERVAL = "5m"
PERIOD = "60d"  # Yahoo Finance max allowed for 5m interval
OUT_PATH = Path("data/backtest_results.json")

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

    # Load existing saved bars so history accumulates over time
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
            continue

        if hasattr(df.columns, "levels"):
            df.columns = [c[0] for c in df.columns]

        # Merge old + new bars keyed by Unix timestamp (int seconds)
        merged = {b["time"]: b for b in existing.get(sym, {}).get("bars", []) if isinstance(b.get("time"), int)}

        for idx, row in df.iterrows():
            ts = int(idx.timestamp())  # Lightweight Charts requires int Unix seconds for intraday
            merged[ts] = {
                "time": ts,
                "open": round(float(row["Open"]), 2),
                "high": round(float(row["High"]), 2),
                "low": round(float(row["Low"]), 2),
                "close": round(float(row["Close"]), 2),
            }

        bars = [merged[k] for k in sorted(merged.keys())]
        results[sym] = {
            "bars": bars,
            "trades": existing.get(sym, {}).get("trades", []),
        }

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "interval": INTERVAL,
        "tickers": results,
    }
    OUT_PATH.write_text(json.dumps(payload, allow_nan=False), encoding="utf-8")
    print(f"Saved {INTERVAL} bars for {len(results)} tickers to {OUT_PATH}")

if __name__ == "__main__":
    main()
