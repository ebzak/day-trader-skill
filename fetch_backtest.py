import json
from datetime import datetime, timezone
from pathlib import Path
import yfinance as yf

INTERVAL = "1h"
PERIOD = "1y"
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
            # Use Unix timestamp (int seconds) for intraday bars in Lightweight Charts
            ts = int(idx.timestamp())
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
        print(f"Loaded {len(bars)} {INTERVAL} bars for {sym}")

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
