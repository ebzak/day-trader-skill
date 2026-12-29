import inspect
import json
import sys
from datetime import date, datetime, time, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
WATCHLIST_PATH = ROOT / "tadawul_watchlist.json"
SNAPSHOT_PATH = ROOT / "tadawul_snapshot.json"
AST = ZoneInfo("Asia/Riyadh")

MARKET_OPEN = (10, 0)
FIRST_BAR_END = (10, 15)
LAST_ENTRY = (14, 30)
MARKET_CLOSE = (15, 0)
FLAT_TIME_STR = "14:55"
TRADING_WEEKDAYS = {6, 0, 1, 2, 3}  # Sun, Mon, Tue, Wed, Thu

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


def to_utc_z(dt):
    utc_dt = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ast_hm(value):
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) >= 5 and text[2] == ":":
        text = text[:5]
    parts = text.split(":")
    if len(parts) != 2:
        return None
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except ValueError:
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return (hour, minute)


def _ensure_aware_utc(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def get_session_status(now=None):
    now = _ensure_aware_utc(now) if now is not None else datetime.now(timezone.utc)
    now_ast = now.astimezone(AST)
    hm = (now_ast.hour, now_ast.minute)

    if now_ast.weekday() not in TRADING_WEEKDAYS:
        return "weekend_closed"
    if hm < MARKET_OPEN:
        return "pre_open"
    if hm < MARKET_CLOSE:
        return "open"
    return "after_close"


def is_off_hours(session_status):
    return session_status in {"pre_open", "after_close", "weekend_closed"}


def load_watchlist(path=WATCHLIST_PATH):
    stocks = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(stocks, list) or not stocks:
        raise ValueError("tadawul_watchlist.json must be a non-empty list")
    valid = []
    for item in stocks:
        if isinstance(item, dict) and item.get("symbol") and item.get("name"):
            sym = str(item["symbol"]).strip()
            yahoo_sym = str(item.get("yahoo_symbol") or f"{sym}.SR").strip()
            entry = dict(item)
            entry["symbol"] = sym
            entry["name"] = str(item["name"]).strip()
            entry["yahoo_symbol"] = yahoo_sym
            valid.append(entry)
    if not valid:
        raise ValueError("tadawul_watchlist.json has no valid symbol/name entries")
    return valid


def _default_http_get(url, params=None, timeout=20):
    target = url
    if params:
        sep = "&" if "?" in target else "?"
        target = f"{target}{sep}{urlencode(params)}"
    req = Request(target, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _extract_payload(raw_payload):
    if hasattr(raw_payload, "json") and callable(raw_payload.json):
        return raw_payload.json()
    if hasattr(raw_payload, "text"):
        text = raw_payload.text() if callable(raw_payload.text) else raw_payload.text
        return json.loads(text)
    if hasattr(raw_payload, "read") and callable(raw_payload.read):
        data = raw_payload.read()
        if isinstance(data, bytes):
            data = data.decode("utf-8")
        return json.loads(data) if isinstance(data, str) else data
    if isinstance(raw_payload, (bytes, str)):
        return json.loads(raw_payload)
    return raw_payload


def _call_fetcher(fetcher, url, params):
    accepts_params = False
    try:
        sig = inspect.signature(fetcher)
        for param in sig.parameters.values():
            if param.name == "params" or param.kind == inspect.Parameter.VAR_KEYWORD:
                accepts_params = True
                break
    except (TypeError, ValueError):
        accepts_params = True

    if accepts_params:
        try:
            return fetcher(url, params=params)
        except TypeError:
            pass
    return fetcher(url)


def fetch_chart_json(yahoo_symbol, interval="5m", range_str="1d", get=None):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{yahoo_symbol}"
    params = {"range": range_str, "interval": interval}
    fetcher = get or _default_http_get
    raw_payload = _call_fetcher(fetcher, url, params)
    payload = _extract_payload(raw_payload)
    if not isinstance(payload, dict):
        raise ValueError(f"no quote chart payload for {yahoo_symbol}")
    return payload


def _coerce_datetime_utc(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        return _ensure_aware_utc(value)
    if isinstance(value, (int, float)):
        ts = float(value)
        if abs(ts) > 1e12:
            ts = ts / 1000.0
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            num = float(text)
            if abs(num) > 1e12:
                num = num / 1000.0
            return datetime.fromtimestamp(num, tz=timezone.utc)
        except ValueError:
            pass
        normalized = text.replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(normalized)
        except ValueError:
            return None
        return _ensure_aware_utc(dt)
    return None


def _get_field(obj, *names):
    if isinstance(obj, dict):
        for name in names:
            if name in obj and obj[name] is not None:
                return obj[name]
    else:
        for name in names:
            val = getattr(obj, name, None)
            if val is not None:
                return val
    return None


def _normalize_bar(bar, fallback_date=None):
    if bar is None:
        return None
    if not isinstance(bar, dict) and not hasattr(bar, "__dict__") and not hasattr(bar, "__slots__"):
        return None

    open_val = _get_field(bar, "open", "o")
    high_val = _get_field(bar, "high", "h")
    low_val = _get_field(bar, "low", "l")
    close_val = _get_field(bar, "close", "c")

    try:
        o_f = float(open_val)
        h_f = float(high_val)
        l_f = float(low_val)
        c_f = float(close_val)
    except (TypeError, ValueError):
        return None
    if o_f <= 0 or h_f <= 0 or l_f <= 0 or c_f <= 0 or l_f > h_f:
        return None

    dt_utc = None
    for key in (
        "dt_utc",
        "timestamp_utc",
        "time_utc",
        "timestamp",
        "ts",
        "time",
        "datetime",
        "dt",
        "bar_time",
        "bar_start",
        "start_time",
        "close_time",
        "bar_end",
        "end_time",
    ):
        val = _get_field(bar, key)
        if val is not None:
            if isinstance(val, (tuple, list)) and len(val) >= 5:
                naive_dt = datetime(int(val[0]), int(val[1]), int(val[2]), int(val[3]), int(val[4]))
                dt_utc = naive_dt.replace(tzinfo=AST).astimezone(timezone.utc)
            else:
                dt_utc = _coerce_datetime_utc(val)
                if dt_utc is None and isinstance(val, str):
                    hm = parse_ast_hm(val)
                    if hm is not None and isinstance(fallback_date, date):
                        dt_ast = datetime.combine(fallback_date, time(hm[0], hm[1]), tzinfo=AST)
                        dt_utc = dt_ast.astimezone(timezone.utc)
            if dt_utc is not None:
                break

    if dt_utc is None:
        for ast_key in ("dt_ast", "ast", "time_ast", "hm_ast", "hm"):
            val = _get_field(bar, ast_key)
            if val is not None:
                if isinstance(val, datetime):
                    dt_ast = val if val.tzinfo else val.replace(tzinfo=AST)
                    dt_utc = dt_ast.astimezone(timezone.utc)
                    break
                if isinstance(val, (tuple, list)) and len(val) == 2 and isinstance(fallback_date, date):
                    dt_ast = datetime.combine(fallback_date, time(int(val[0]), int(val[1])), tzinfo=AST)
                    dt_utc = dt_ast.astimezone(timezone.utc)
                    break
                if isinstance(val, str):
                    parsed = _coerce_datetime_utc(val)
                    if parsed is not None:
                        dt_utc = parsed
                        break
                    hm = parse_ast_hm(val)
                    if hm is not None and isinstance(fallback_date, date):
                        dt_ast = datetime.combine(fallback_date, time(hm[0], hm[1]), tzinfo=AST)
                        dt_utc = dt_ast.astimezone(timezone.utc)
                        break

    if dt_utc is None:
        d = _get_field(bar, "date_ast", "date", "session_date")
        hm = _get_field(bar, "hm_ast", "hm")
        if isinstance(d, str):
            try:
                d = date.fromisoformat(d)
            except ValueError:
                d = None
        if isinstance(hm, str):
            hm = parse_ast_hm(hm)
        if isinstance(d, date) and isinstance(hm, (tuple, list)) and len(hm) == 2:
            dt_ast = datetime.combine(d, time(int(hm[0]), int(hm[1])), tzinfo=AST)
            dt_utc = dt_ast.astimezone(timezone.utc)

    if dt_utc is None:
        return None

    dt_ast = dt_utc.astimezone(AST)
    raw_in_prog = _get_field(bar, "in_progress", "is_in_progress")
    if isinstance(raw_in_prog, str):
        in_progress = raw_in_prog.strip().lower() in {"1", "true", "yes", "in_progress", "forming"}
    else:
        in_progress = bool(raw_in_prog)

    return {
        "dt_utc": dt_utc,
        "dt_ast": dt_ast,
        "date_ast": dt_ast.date(),
        "hm_ast": (dt_ast.hour, dt_ast.minute),
        "open": o_f,
        "high": h_f,
        "low": l_f,
        "close": c_f,
        "in_progress": in_progress,
    }


def parse_bars(chart_payload):
    if not isinstance(chart_payload, dict):
        return [], None
    result = ((chart_payload.get("chart") or {}).get("result") or [None])[0]
    if not isinstance(result, dict):
        return [], None

    meta = result.get("meta") or {}
    currency = meta.get("currency")
    timestamps = result.get("timestamp") or []
    quote_block = (((result.get("indicators") or {}).get("quote")) or [None])[0] or {}
    opens = quote_block.get("open") or []
    highs = quote_block.get("high") or []
    lows = quote_block.get("low") or []
    closes = quote_block.get("close") or []

    bars = []
    count = min(len(timestamps), len(opens), len(highs), len(lows), len(closes))
    for i in range(count):
        ts = timestamps[i]
        o = opens[i]
        h = highs[i]
        l = lows[i]
        c = closes[i]
        if ts is None or any(v is None for v in (o, h, l, c)):
            continue
        normalized = _normalize_bar({"timestamp": ts, "open": o, "high": h, "low": l, "close": c})
        if normalized is not None:
            bars.append(normalized)

    return bars, currency


def calculate_exit_plan(bars, now=None):
    explicit_now = now is not None
    ref_now = _ensure_aware_utc(now) if explicit_now else datetime.now(timezone.utc)
    now_ast = ref_now.astimezone(AST)

    if explicit_now:
        session_status = get_session_status(ref_now)
        if session_status == "weekend_closed":
            return {
                "status": "market_closed",
                "detail": "Tadawul is closed on weekends (normal session is Sunday-Thursday, 10:00-15:00 AST).",
            }
        if session_status == "pre_open":
            return {
                "status": "waiting",
                "detail": "Waiting for the Tadawul session to open at 10:00 AST.",
            }

    normalized_bars = []
    for raw in bars or []:
        norm = _normalize_bar(raw, fallback_date=now_ast.date())
        if norm is not None and not norm["in_progress"]:
            normalized_bars.append(norm)

    if not normalized_bars:
        return {
            "status": "unavailable",
            "detail": "No completed 5-minute Tadawul bars returned yet for today's session.",
        }

    normalized_bars.sort(key=lambda b: b["dt_ast"])

    target_date = now_ast.date()
    today_matches = [b for b in normalized_bars if b["date_ast"] == target_date]
    if not today_matches:
        target_date = normalized_bars[-1]["date_ast"]
        if not explicit_now:
            now_ast = normalized_bars[-1]["dt_ast"]

    session_bars = [
        b
        for b in normalized_bars
        if b["date_ast"] == target_date
        and MARKET_OPEN <= b["hm_ast"] < MARKET_CLOSE
        and (
            b["dt_ast"] <= now_ast
            if b["date_ast"] == now_ast.date()
            else b["hm_ast"] <= (now_ast.hour, now_ast.minute)
        )
    ]

    if not session_bars:
        return {
            "status": "unavailable",
            "detail": "No completed 5-minute Tadawul bars returned yet for today's session.",
        }

    opening_bars = [b for b in session_bars if MARKET_OPEN <= b["hm_ast"] < FIRST_BAR_END]
    if len(opening_bars) < 3 or (now_ast.hour, now_ast.minute) < FIRST_BAR_END:
        return {
            "status": "waiting",
            "detail": "Waiting for the first 15-minute opening range (10:00-10:15 AST) to complete.",
        }

    or_high = max(b["high"] for b in opening_bars)
    or_low = min(b["low"] for b in opening_bars)
    or_mid = (or_high + or_low) / 2.0
    opening_range = {"high": round(or_high, 4), "low": round(or_low, 4)}

    trigger_bar = None
    for b in session_bars:
        if b["hm_ast"] < FIRST_BAR_END:
            continue
        if b["hm_ast"] > LAST_ENTRY:
            break
        if b["close"] > or_high:
            trigger_bar = b
            break

    if trigger_bar is None:
        if (now_ast.hour, now_ast.minute) > LAST_ENTRY:
            return {
                "status": "expired",
                "opening_range": opening_range,
                "detail": "No 5-minute close above the opening-range high occurred before the 14:30 AST entry cutoff.",
            }
        return {
            "status": "no_trigger",
            "opening_range": opening_range,
            "detail": "No completed 5-minute bar has closed above the opening-range high yet.",
        }

    entry = trigger_bar["close"]
    stop = or_mid
    risk = entry - stop
    if risk <= 0:
        return {
            "status": "no_trigger",
            "opening_range": opening_range,
            "detail": "Breakout close is at or below the opening-range midpoint.",
        }

    target = entry + 2.0 * risk
    reward_risk = (target - entry) / risk
    age_minutes = max(0, int((now_ast - trigger_bar["dt_ast"]).total_seconds() // 60))

    return {
        "status": "triggered",
        "entry": round(entry, 4),
        "stop": round(stop, 4),
        "target": round(target, 4),
        "reward_risk": round(reward_risk, 2),
        "opening_range": opening_range,
        "entry_time_utc": to_utc_z(trigger_bar["dt_utc"]),
        "entry_time_ast": trigger_bar["dt_ast"].strftime("%H:%M"),
        "signal_age_minutes": age_minutes,
        "late_trigger": age_minutes > 5,
        "flat_by_ast": FLAT_TIME_STR,
        "detail": "Long signal on first 5-minute close above opening-range high; stop at range midpoint, 2R target.",
    }


def fetch_yahoo_quote(yahoo_symbol, symbol=None, name=None, *, get=None, now=None):
    now = _ensure_aware_utc(now) if now is not None else datetime.now(timezone.utc)

    resolved_yahoo_symbol = str(yahoo_symbol).strip()
    resolved_symbol = str(symbol or resolved_yahoo_symbol.removesuffix(".SR")).strip()

    payload = fetch_chart_json(resolved_yahoo_symbol, interval="5m", range_str="1d", get=get)
    bars, currency = parse_bars(payload)
    result = ((payload.get("chart") or {}).get("result") or [None])[0] or {}
    meta = result.get("meta") or {}

    if not currency:
        currency = meta.get("currency")

    price = meta.get("regularMarketPrice")
    market_time = meta.get("regularMarketTime")
    if price is None and bars:
        price = bars[-1]["close"]
    if market_time is None and bars:
        market_time = int(bars[-1]["dt_utc"].timestamp())

    if price is None or market_time is None:
        raise ValueError(f"no quote price or timestamp for {resolved_yahoo_symbol}")

    price_float = float(price)
    if price_float <= 0:
        raise ValueError(f"no quote positive price for {resolved_yahoo_symbol}")

    quote_dt = _coerce_datetime_utc(market_time)
    if quote_dt is None:
        raise ValueError(f"no quote valid timestamp for {resolved_yahoo_symbol}")

    if not currency or str(currency).upper() != "SAR":
        raise ValueError(f"expected SAR currency, got {currency!r} for {resolved_yahoo_symbol}")

    exit_plan = calculate_exit_plan(bars, now=now)

    quote = {
        "symbol": resolved_symbol,
        "yahoo_symbol": resolved_yahoo_symbol,
        "price": round(price_float, 4),
        "currency": "SAR",
        "quote_time_utc": to_utc_z(quote_dt),
        "exit_plan": exit_plan,
    }
    if name:
        quote["name"] = str(name).strip()
    return quote


def main():
    run_time = datetime.now(timezone.utc)
    run_ast_str = run_time.astimezone(AST).strftime("%Y-%m-%d %H:%M:%S AST")
    session_status = get_session_status(run_time)
    off_hours = is_off_hours(session_status)

    watchlist = load_watchlist()
    quotes = []
    errors = []

    for item in watchlist:
        symbol = item["symbol"]
        yahoo_symbol = item["yahoo_symbol"]
        name = item["name"]
        try:
            quote = fetch_yahoo_quote(yahoo_symbol, symbol, name, now=run_time)
            quotes.append(quote)
            plan_status = quote["exit_plan"].get("status", "unknown")
            quote_ast = (
                datetime.fromisoformat(quote["quote_time_utc"].replace("Z", "+00:00"))
                .astimezone(AST)
                .strftime("%m-%d %H:%M AST")
            )
            if off_hours:
                print(
                    f"OK {yahoo_symbol}: {quote['price']} {quote['currency']} "
                    f"(close/last {quote_ast}, plan={plan_status})"
                )
            else:
                print(
                    f"OK {yahoo_symbol}: {quote['price']} {quote['currency']} "
                    f"({quote_ast}, plan={plan_status})"
                )
        except (HTTPError, URLError, TimeoutError, ValueError, KeyError, json.JSONDecodeError) as exc:
            msg = f"{yahoo_symbol}: {exc}"
            errors.append(msg)
            print(f"WARN Unavailable {msg}", file=sys.stderr)

    if not quotes:
        print("ERROR: No valid Tadawul quotes retrieved from Yahoo Finance.", file=sys.stderr)
        sys.exit(1)

    snapshot = {
        "source": "Yahoo Finance",
        "session_status": session_status,
        "updated_at_utc": to_utc_z(run_time),
        "quotes": quotes,
    }
    SNAPSHOT_PATH.write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")

    mode_note = "off-hours last-close snapshot" if off_hours else "active session snapshot"
    print(f"Saved {len(quotes)} quotes ({session_status}, {mode_note}) at {run_ast_str}; errors={len(errors)}")


if __name__ == "__main__":
    main()
