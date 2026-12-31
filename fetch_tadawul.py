"""Complete Tadawul (.SR) watchlist loader, Yahoo chart/quote fetcher, freshness evaluator,
full-day R-multiple exit target builder (`calculate_exit_plan`), snapshot writer, and
Claude/Ollama snapshot compactor (`fetch_tadawul.py`).
"""

from __future__ import annotations

import argparse
import datetime
import json
import math
from pathlib import Path
from typing import Any, Callable

import requests

DEFAULT_WATCHLIST = [
    {"symbol": "2222", "yahoo_symbol": "2222.SR", "name": "Saudi Aramco"},
    {"symbol": "1120", "yahoo_symbol": "1120.SR", "name": "Al Rajhi Bank"},
    {"symbol": "2010", "yahoo_symbol": "2010.SR", "name": "SABIC"},
    {"symbol": "7010", "yahoo_symbol": "7010.SR", "name": "STC"},
    {"symbol": "1180", "yahoo_symbol": "1180.SR", "name": "SNB"},
    {"symbol": "1211", "yahoo_symbol": "1211.SR", "name": "Ma'aden"},
    {"symbol": "2350", "yahoo_symbol": "2350.SR", "name": "Saudi Kayan"},
    {"symbol": "4020", "yahoo_symbol": "4020.SR", "name": "Saudi Real Estate"},
    {"symbol": "4003", "yahoo_symbol": "4003.SR", "name": "Extra"},
    {"symbol": "4190", "yahoo_symbol": "4190.SR", "name": "Jarir Marketing"},
    {"symbol": "2082", "yahoo_symbol": "2082.SR", "name": "ACWA Power"},
    {"symbol": "5110", "yahoo_symbol": "5110.SR", "name": "Saudi Electricity"},
    {"symbol": "1010", "yahoo_symbol": "1010.SR", "name": "Riyad Bank"},
    {"symbol": "1060", "yahoo_symbol": "1060.SR", "name": "SAB"},
    {"symbol": "1150", "yahoo_symbol": "1150.SR", "name": "Alinma Bank"},
    {"symbol": "2280", "yahoo_symbol": "2280.SR", "name": "Almarai"},
    {"symbol": "4200", "yahoo_symbol": "4200.SR", "name": "Aldrees"},
    {"symbol": "6010", "yahoo_symbol": "6010.SR", "name": "NADEC"},
    {"symbol": "2380", "yahoo_symbol": "2380.SR", "name": "Petro Rabigh"},
    {"symbol": "1830", "yahoo_symbol": "1830.SR", "name": "Leejam Sports"},
    {"symbol": "4030", "yahoo_symbol": "4030.SR", "name": "Bahri"},
    {"symbol": "2050", "yahoo_symbol": "2050.SR", "name": "Savola Group"},
    {"symbol": "3010", "yahoo_symbol": "3010.SR", "name": "Arabian Cement"},
    {"symbol": "2320", "yahoo_symbol": "2320.SR", "name": "Al Babtain Power and Telecom"},
]

YAHOO_USER_AGENT = "Mozilla/5.0 (compatible; DayTraderSkill/1.0)"
AST_TZ = datetime.timezone(datetime.timedelta(hours=3), name="AST")


def floor_halala(val: float) -> float:
    """Floor SAR prices, stops, and targets to whole halalas (0.01 SAR)."""
    return math.floor(float(val) * 100.0 + 1e-12) / 100.0


def normalize_quote_timestamp(raw_ts: str | None) -> str | None:
    """Normalize an ISO-8601 timestamp string to canonical UTC YYYY-MM-DDTHH:MM:SZ."""
    if not raw_ts or not isinstance(raw_ts, str):
        return None
    cleaned = raw_ts.strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(value: Any) -> datetime.datetime | None:
    """Parse an ISO-8601 string, epoch number, or datetime into a UTC datetime."""
    if isinstance(value, datetime.datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=datetime.timezone.utc)
        return value.astimezone(datetime.timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.datetime.fromtimestamp(float(value), tz=datetime.timezone.utc)
    if isinstance(value, str):
        norm = normalize_quote_timestamp(value)
        if not norm:
            return None
        return datetime.datetime.fromisoformat(norm.replace("Z", "+00:00"))
    return None


def minutes_between(later: datetime.datetime, earlier: datetime.datetime | None) -> float | None:
    """Return elapsed minutes between two UTC datetimes rounded to 1 decimal place."""
    if earlier is None:
        return None
    return round((later - earlier).total_seconds() / 60.0, 1)


def load_watchlist(watchlist_path: str | Path | None = None) -> list[dict[str, Any]]:
    """Load Tadawul watchlist items from JSON file or fall back to DEFAULT_WATCHLIST."""
    candidates: list[Path] = []
    if watchlist_path:
        candidates.append(Path(watchlist_path))
    else:
        repo_root = Path(__file__).resolve().parent
        candidates.extend([
            repo_root / "tadawul_watchlist.json",
            repo_root / "trader-analyst" / "tadawul_watchlist.json",
        ])

    for path in candidates:
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                normalized: list[dict[str, Any]] = []
                for item in raw:
                    if isinstance(item, str):
                        sym = item.replace(".SR", "").strip()
                        ys = item if item.endswith(".SR") else f"{sym}.SR"
                        normalized.append({"symbol": sym, "yahoo_symbol": ys, "name": ys})
                    elif isinstance(item, dict):
                        sym = str(item.get("symbol") or item.get("yahoo_symbol", "")).replace(".SR", "").strip()
                        ys = str(item.get("yahoo_symbol") or (f"{sym}.SR" if sym else "")).strip()
                        normalized.append({
                            "symbol": sym,
                            "yahoo_symbol": ys,
                            "name": item.get("name") or ys,
                        })
                if normalized:
                    return normalized
            elif isinstance(raw, dict) and isinstance(raw.get("quotes"), list):
                return list(raw["quotes"])

    return [dict(item) for item in DEFAULT_WATCHLIST]


def _call_get(
    get_fn: Callable[..., Any] | None,
    session: requests.Session | None,
    url: str,
    params: dict[str, Any],
    headers: dict[str, str],
    timeout: float,
) -> Any:
    """Invoke a custom GET callable or session.get across common test stub signatures."""
    if callable(get_fn):
        try:
            return get_fn(url, params=params, headers=headers, timeout=timeout)
        except TypeError:
            try:
                return get_fn(url, params=params, headers=headers)
            except TypeError:
                try:
                    return get_fn(url, params=params)
                except TypeError:
                    return get_fn(url)
    client = session if session is not None else requests.Session()
    return client.get(url, params=params, headers=headers, timeout=timeout)


def _extract_payload(resp: Any) -> dict[str, Any]:
    """Extract JSON dict from a response object or dict stub."""
    if isinstance(resp, dict):
        return resp
    if hasattr(resp, "raise_for_status"):
        resp.raise_for_status()
    if hasattr(resp, "json") and callable(resp.json):
        data = resp.json()
        return data if isinstance(data, dict) else {}
    if hasattr(resp, "text") and isinstance(resp.text, str):
        data = json.loads(resp.text)
        return data if isinstance(data, dict) else {}
    return {}


def _extract_intraday_bars(timestamps: list[Any], q0: dict[str, Any]) -> list[dict[str, Any]]:
    """Convert Yahoo Finance chart arrays into bar dictionaries for calculate_exit_plan."""
    opens = q0.get("open") or []
    highs = q0.get("high") or []
    lows = q0.get("low") or []
    closes = q0.get("close") or []
    volumes = q0.get("volume") or []

    count = max(len(timestamps), len(closes), len(highs), len(lows))
    bars: list[dict[str, Any]] = []
    for i in range(count):
        ts = timestamps[i] if i < len(timestamps) else None
        c_val = closes[i] if i < len(closes) else None
        if not isinstance(c_val, (int, float)) or isinstance(c_val, bool):
            continue
        o_val = opens[i] if i < len(opens) and isinstance(opens[i], (int, float)) else c_val
        h_val = highs[i] if i < len(highs) and isinstance(highs[i], (int, float)) else c_val
        l_val = lows[i] if i < len(lows) and isinstance(lows[i], (int, float)) else c_val
        v_val = volumes[i] if i < len(volumes) and isinstance(volumes[i], (int, float)) else 0

        bar: dict[str, Any] = {
            "open": round(float(o_val), 2),
            "high": round(float(h_val), 2),
            "low": round(float(l_val), 2),
            "close": round(float(c_val), 2),
            "volume": int(v_val),
        }
        if isinstance(ts, (int, float)) and not isinstance(ts, bool):
            bar["time_utc"] = (
                datetime.datetime.fromtimestamp(float(ts), tz=datetime.timezone.utc)
                .strftime("%Y-%m-%dT%H:%M:%SZ")
            )
        bars.append(bar)
    return bars


def fetch_yahoo_quote(
    symbol: str,
    interval: str = "5m",
    range_window: str = "1d",
    session: requests.Session | None = None,
    get: Callable[..., Any] | None = None,
    timeout: float = 10.0,
    **kwargs: Any,
) -> dict[str, Any]:
    """Fetch delayed Tadawul quote/chart data and intraday bars from Yahoo Finance."""
    if get is None and callable(kwargs.get("get_fn")):
        get = kwargs["get_fn"]
    if get is None and callable(kwargs.get("http_get")):
        get = kwargs["http_get"]
    if kwargs.get("range") and range_window == "1d":
        range_window = str(kwargs["range"])

    yahoo_symbol = symbol if str(symbol).endswith(".SR") else f"{str(symbol).replace('.SR', '').strip()}.SR"
    clean_symbol = yahoo_symbol[:-3]
    headers = {"User-Agent": YAHOO_USER_AGENT}
    params = {"interval": interval, "range": range_window, "includePrePost": "false"}
    endpoints = [
        f"https://query2.finance.yahoo.com/v8/finance/chart/{yahoo_symbol}",
        f"https://query1.finance.yahoo.com/v8/finance/chart/{yahoo_symbol}",
    ]

    last_error: str | None = None
    for idx, url in enumerate(endpoints):
        try:
            resp = _call_get(get, session, url, params=params, headers=headers, timeout=timeout)
            status_code = getattr(resp, "status_code", 200)
            if status_code == 403:
                last_error = "HTTP 403"
                break
            if status_code == 404:
                last_error = "HTTP 404"
                break
            if status_code in (429, 500, 502, 503, 504):
                reason = getattr(resp, "reason", "") or ""
                last_error = f"HTTP {status_code} {reason}".strip()
                if idx + 1 < len(endpoints):
                    continue
                break

            payload = _extract_payload(resp)
            chart = (payload or {}).get("chart") or {}
            if chart.get("error"):
                last_error = str(chart["error"])
                continue
            results = chart.get("result") or []
            if not results:
                last_error = "empty chart result"
                continue

            res0 = results[0]
            meta = res0.get("meta") or {}
            timestamps = res0.get("timestamp") or []
            quote_blocks = ((res0.get("indicators") or {}).get("quote")) or [{}]
            q0 = quote_blocks[0] if quote_blocks else {}
            closes = q0.get("close") or []
            volumes = q0.get("volume") or []

            latest_price = meta.get("regularMarketPrice")
            if latest_price is None:
                for c in reversed(closes):
                    if isinstance(c, (int, float)):
                        latest_price = float(c)
                        break

            prev_close = meta.get("chartPreviousClose")
            if prev_close is None:
                prev_close = meta.get("previousClose")

            market_ts = meta.get("regularMarketTime")
            if market_ts is None and timestamps:
                for ts in reversed(timestamps):
                    if isinstance(ts, (int, float)):
                        market_ts = ts
                        break

            quote_time_utc = None
            if isinstance(market_ts, (int, float)):
                quote_time_utc = (
                    datetime.datetime.fromtimestamp(float(market_ts), tz=datetime.timezone.utc)
                    .strftime("%Y-%m-%dT%H:%M:%SZ")
                )

            total_vol = meta.get("regularMarketVolume")
            if total_vol is None:
                valid_vols = [float(v) for v in volumes if isinstance(v, (int, float))]
                total_vol = sum(valid_vols) if valid_vols else None

            change_pct = None
            if isinstance(latest_price, (int, float)) and isinstance(prev_close, (int, float)) and prev_close:
                change_pct = round(((float(latest_price) - float(prev_close)) / float(prev_close)) * 100.0, 2)

            bars = _extract_intraday_bars(timestamps, q0)

            return {
                "symbol": clean_symbol,
                "yahoo_symbol": yahoo_symbol,
                "currency": meta.get("currency") or "SAR",
                "price": round(float(latest_price), 2) if isinstance(latest_price, (int, float)) else None,
                "prev_close": round(float(prev_close), 2) if isinstance(prev_close, (int, float)) else None,
                "change_percent": change_pct,
                "volume": int(total_vol) if isinstance(total_vol, (int, float)) else None,
                "quote_time_utc": quote_time_utc,
                "bars": bars,
                "source": "yahoo_chart",
                "error": None,
            }
        except Exception as exc:  # noqa: BLE001
            last_error = str(exc)
            if idx + 1 < len(endpoints):
                continue

    return {
        "symbol": clean_symbol,
        "yahoo_symbol": yahoo_symbol,
        "currency": "SAR",
        "price": None,
        "prev_close": None,
        "change_percent": None,
        "volume": None,
        "quote_time_utc": None,
        "bars": [],
        "source": "yahoo_chart",
        "error": last_error or "quote fetch failed",
    }


def build_full_day_target(
    entry: float,
    stop: float,
    r_multiple: float = 3.0,
    max_r_multiple: float = 4.0,
) -> dict[str, Any] | None:
    """Build a same-session full-day target (3.0R-4.0R, floored to halalas) with 14:55 AST flat-by."""
    if entry is None or stop is None or entry <= 0 or stop <= 0 or entry <= stop:
        return None
    if r_multiple < 1.0 or r_multiple > max_r_multiple:
        return None
    risk_per_share = round(entry - stop, 4)
    target = floor_halala(entry + r_multiple * risk_per_share)
    reward_per_share = round(target - entry, 4)
    rr = round(reward_per_share / risk_per_share, 2)
    return {
        "status": "eligible",
        "reason": "full-day R-multiple target plan",
        "mode": "full_day_target",
        "entry": round(entry, 2),
        "stop": round(stop, 2),
        "risk_per_share": risk_per_share,
        "reward_per_share": reward_per_share,
        "r_multiple": r_multiple,
        "reward_to_risk": rr,
        "target": target,
        "entry_cutoff_ast": "14:30 AST",
        "flat_by_ast": "14:55 AST",
    }


def full_day_stretch_from_or(
    entry: float,
    or_high: float,
    or_low: float,
    change_percent: float = 0.0,
    volume: float = 0.0,
    median_volume: float = 0.0,
    is_fresh_and_confirmed: bool = False,
) -> dict[str, Any] | None:
    """Full-day target anchored to the 15-minute opening-range midpoint stop."""
    if entry is None or or_high is None or or_low is None:
        return None
    if entry <= 0 or or_high <= 0 or or_low <= 0 or or_high <= or_low:
        return None
    or_mid = floor_halala((or_high + or_low) / 2.0)
    stop = or_mid if or_mid < entry else floor_halala(entry - max(0.08, 0.006 * entry))
    if stop >= entry:
        return None
    vol_ratio = (volume / median_volume) if median_volume and median_volume > 0 else 1.0
    if change_percent >= 1.2 and vol_ratio >= 1.0:
        r_mult = 4.0
    elif change_percent >= 0.5 and vol_ratio >= 0.5:
        r_mult = 3.5
    else:
        r_mult = 3.0
    plan = build_full_day_target(entry=entry, stop=stop, r_multiple=r_mult)
    if plan is None:
        return None
    plan["status"] = "eligible"
    plan["reason"] = (
        "opening-range breakout above OR high"
        if entry > or_high
        else "opening-range midpoint exit plan"
    )
    plan["or_high"] = round(or_high, 2)
    plan["or_low"] = round(or_low, 2)
    plan["or_midpoint_stop"] = or_mid
    plan["vol_ratio"] = round(vol_ratio, 2)
    plan["execution_eligible"] = bool(is_fresh_and_confirmed and plan["reward_to_risk"] >= 1.0)
    return plan


def _bar_price(bar: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    for k in keys:
        v = bar.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
    return None


def _bar_time_utc(bar: dict[str, Any]) -> datetime.datetime | None:
    for k in ("time_utc", "timestamp_utc", "quote_time_utc", "datetime", "time", "ts", "timestamp"):
        if k in bar and bar[k] is not None:
            dt = parse_utc(bar[k])
            if dt is not None:
                return dt
    return None


def _calculate_exit_plan_from_bars(
    bars: list[Any],
    now_dt: Any = None,
    r_multiple: float = 3.0,
) -> dict[str, Any]:
    """Build an exit plan from bar rows + reference timestamp (`now_dt`)."""
    dict_bars = [b for b in bars if isinstance(b, dict)]
    if not dict_bars:
        return {
            "status": "unavailable",
            "reason": "no bar data",
            "entry_cutoff_ast": "14:30 AST",
            "flat_by_ast": "14:55 AST",
        }

    ref_utc = parse_utc(now_dt) if now_dt is not None else None
    last_bar = dict_bars[-1]
    last_close = _bar_price(last_bar, ("close", "c", "price", "last"))
    if last_close is None or last_close <= 0:
        return {
            "status": "unavailable",
            "reason": "missing close price",
            "entry_cutoff_ast": "14:30 AST",
            "flat_by_ast": "14:55 AST",
        }

    bar_dt = _bar_time_utc(last_bar)
    if ref_utc is not None and bar_dt is not None:
        age_min = minutes_between(ref_utc, bar_dt)
        if age_min is not None and age_min > 45.0:
            return {
                "status": "stale_quote",
                "reason": f"bar age {age_min}m exceeds 45m limit",
                "entry": round(last_close, 2),
                "entry_cutoff_ast": "14:30 AST",
                "flat_by_ast": "14:55 AST",
            }
        now_ast = ref_utc.astimezone(AST_TZ)
        if now_ast.hour > 14 or (now_ast.hour == 14 and now_ast.minute > 30):
            return {
                "status": "after_cutoff",
                "reason": "past 14:30 AST entry cutoff",
                "entry": round(last_close, 2),
                "entry_cutoff_ast": "14:30 AST",
                "flat_by_ast": "14:55 AST",
            }

    or_slice = dict_bars[: min(3, len(dict_bars))]
    highs = [h for h in (_bar_price(b, ("high", "h")) for b in or_slice) if h is not None and h > 0]
    lows = [lo for lo in (_bar_price(b, ("low", "l")) for b in or_slice) if lo is not None and lo > 0]
    vols = [v for v in (_bar_price(b, ("volume", "v")) for b in dict_bars) if v is not None and v >= 0]
    med_vol = sorted(vols)[len(vols) // 2] if vols else 0.0
    last_vol = vols[-1] if vols else 0.0

    first_open = _bar_price(dict_bars[0], ("open", "o", "close", "c")) or last_close
    chg_pct = ((last_close - first_open) / first_open * 100.0) if first_open > 0 else 0.0

    if highs and lows and max(highs) > min(lows):
        plan = full_day_stretch_from_or(
            entry=last_close,
            or_high=max(highs),
            or_low=min(lows),
            change_percent=chg_pct,
            volume=last_vol,
            median_volume=med_vol,
            is_fresh_and_confirmed=True,
        )
        if plan is not None:
            plan["status"] = "eligible"
            plan.setdefault("reason", "opening-range exit plan")
            return plan

    stop = floor_halala(last_close - max(0.08, 0.006 * last_close))
    plan = build_full_day_target(entry=last_close, stop=stop, r_multiple=r_multiple)
    if plan is not None:
        plan["status"] = "eligible"
        plan.setdefault("reason", "fallback stop/target exit plan")
        return plan

    return {
        "status": "unavailable",
        "reason": "unable to compute valid stop/target",
        "entry_cutoff_ast": "14:30 AST",
        "flat_by_ast": "14:55 AST",
    }


def calculate_exit_plan(
    entry: Any = None,
    stop: Any = None,
    or_high: float | None = None,
    or_low: float | None = None,
    r_multiple: float = 3.0,
    change_percent: float = 0.0,
    volume: float = 0.0,
    median_volume: float = 0.0,
    is_fresh_and_confirmed: bool = False,
    **kwargs: Any,
) -> dict[str, Any] | None:
    """Calculate exit plan from (bars_list, now_dt) or from numeric (entry, stop, ...)."""
    if isinstance(entry, list):
        return _calculate_exit_plan_from_bars(
            bars=entry,
            now_dt=stop if stop is not None else kwargs.get("now_dt"),
            r_multiple=float(kwargs.get("r_multiple", r_multiple)),
        )

    if entry is None and isinstance(kwargs.get("price"), (int, float)):
        entry = float(kwargs["price"])
    if not isinstance(entry, (int, float)) or isinstance(entry, bool) or float(entry) <= 0:
        return None

    entry_f = float(entry)
    if isinstance(or_high, (int, float)) and isinstance(or_low, (int, float)) and or_high > or_low > 0:
        return full_day_stretch_from_or(
            entry=entry_f,
            or_high=float(or_high),
            or_low=float(or_low),
            change_percent=float(change_percent or 0.0),
            volume=float(volume or 0.0),
            median_volume=float(median_volume or 0.0),
            is_fresh_and_confirmed=bool(is_fresh_and_confirmed),
        )

    if isinstance(stop, (int, float)) and not isinstance(stop, bool) and 0 < float(stop) < entry_f:
        plan = build_full_day_target(
            entry=entry_f,
            stop=float(stop),
            r_multiple=float(r_multiple),
        )
        if plan is not None:
            plan["execution_eligible"] = bool(is_fresh_and_confirmed and plan["reward_to_risk"] >= 1.0)
        return plan

    fallback_stop = floor_halala(entry_f - max(0.08, 0.006 * entry_f))
    plan = build_full_day_target(
        entry=entry_f,
        stop=fallback_stop,
        r_multiple=float(r_multiple),
    )
    if plan is not None:
        plan["execution_eligible"] = False
    return plan


def evaluate_quote_freshness(
    quote: dict[str, Any],
    ref_dt: datetime.datetime,
    max_quote_age_minutes: float = 45.0,
    max_signal_age_minutes: float = 30.0,
) -> dict[str, Any]:
    """Evaluate quote and signal freshness cleanly against reference UTC time."""
    plan = quote.get("exit_plan") or {}
    status = plan.get("status") or quote.get("status")
    norm_quote_ts = normalize_quote_timestamp(quote.get("quote_time_utc"))
    quote_dt = parse_utc(norm_quote_ts)
    quote_age = minutes_between(ref_dt, quote_dt)

    norm_entry_ts = normalize_quote_timestamp(plan.get("entry_time_utc"))
    entry_dt = parse_utc(norm_entry_ts)
    signal_age = minutes_between(ref_dt, entry_dt)

    if quote_dt is None:
        quote_fresh = False
        reason = "missing quote timestamp"
    elif quote_age is not None and quote_age > max_quote_age_minutes:
        quote_fresh = False
        reason = f"quote age {quote_age}m exceeds {max_quote_age_minutes:.0f}m limit"
    else:
        quote_fresh = True
        reason = "fresh quote"

    signal_stale = bool(signal_age is not None and signal_age > max_signal_age_minutes)
    if not quote_fresh:
        action = "SKIP (STALE QUOTE)"
    elif quote_fresh and not signal_stale and status in {"active", "eligible", "triggered"}:
        action = "ELIGIBLE"
    else:
        action = "WAIT / BLOCKED"

    return {
        "symbol": quote.get("yahoo_symbol") or quote.get("symbol"),
        "price": quote.get("price"),
        "quote_time_utc": norm_quote_ts,
        "quote_age_minutes": quote_age,
        "quote_fresh": quote_fresh,
        "quote_stale_over_45m": not quote_fresh if quote_dt is not None else True,
        "signal_age_minutes": signal_age,
        "signal_over_30m": signal_stale,
        "action": action,
        "reason": reason,
        "flat_by_ast": "14:55 AST",
    }


def compact_snapshot_for_claude(
    snapshot_path: str,
    reference_utc: str,
    output_path: str | None = None,
) -> str:
    """Produce a compact JSON payload for read-only Claude/Ollama auditing."""
    data = json.loads(Path(snapshot_path).read_text(encoding="utf-8"))
    ref = parse_utc(reference_utc)
    if ref is None:
        raise ValueError("Invalid or missing reference_utc")

    quotes_out = []
    for q in data.get("quotes", []):
        plan = q.get("exit_plan") or {}
        eval_info = evaluate_quote_freshness(q, ref)
        quotes_out.append({
            "symbol": q.get("symbol") or q.get("yahoo_symbol"),
            "currency": q.get("currency") or "SAR",
            "price": q.get("price"),
            "prev_close": q.get("prev_close"),
            "change_percent": q.get("change_percent"),
            "volume": q.get("volume"),
            "quote_time_utc": eval_info["quote_time_utc"],
            "quote_age_minutes_at_reference": eval_info["quote_age_minutes"],
            "quote_stale_over_45m": eval_info["quote_stale_over_45m"],
            "quote_status_reason": eval_info["reason"],
            "status": plan.get("status") or q.get("status"),
            "reason": plan.get("reason") or q.get("reason"),
            "opening_range": plan.get("opening_range"),
            "entry_time_utc": plan.get("entry_time_utc"),
            "entry": plan.get("entry"),
            "stop": plan.get("stop"),
            "target": plan.get("target"),
            "flat_by_ast": plan.get("flat_by_ast") or data.get("flat_by_ast") or "14:55 AST",
            "signal_age_minutes_at_reference": eval_info["signal_age_minutes"],
            "signal_over_30m": eval_info["signal_over_30m"],
            "file_signal_age_minutes": plan.get("signal_age_minutes"),
        })

    trimmed = {
        "updated_at_utc": normalize_quote_timestamp(data.get("updated_at_utc")),
        "reference_utc": ref.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "flat_by_ast": data.get("flat_by_ast") or "14:55 AST",
        "quote_count": len(quotes_out),
        "quotes": quotes_out,
    }

    compact_str = json.dumps(trimmed, ensure_ascii=False, separators=(",", ":"))
    if output_path:
        Path(output_path).write_text(compact_str, encoding="utf-8")
    return compact_str


def build_claude_prompt(snapshot_path: str, reference_utc: str) -> str:
    """Build a strict read-only audit prompt for Claude or Ollama."""
    ref = parse_utc(reference_utc)
    if ref is None:
        raise ValueError("Invalid or missing reference_utc")
    now_ast = ref.astimezone(AST_TZ).strftime("%Y-%m-%d %H:%M:%S AST")
    compact_json = compact_snapshot_for_claude(snapshot_path, reference_utc)
    return (
        "You are a strict read-only trading snapshot analyst for Tadawul (.SR) watchlists.\n"
        "Analyze ONLY the JSON snapshot and reference time provided below. Do NOT invent, estimate, "
        "round differently, or look up external prices, volumes, timestamps, or tickers.\n\n"
        "HARD GUARDRAILS (NEVER OVERRIDE OR BYPASS):\n"
        "1. Ground every price, change, volume, timestamp, and status in the provided JSON and reference time.\n"
        "2. Never mark a symbol eligible, ready, or actionable if quote_stale_over_45m is true, "
        "signal_over_30m is true, or status is not active/eligible.\n"
        "3. Informational planning only—not financial advice. Yahoo Finance chart data is unofficial/delayed.\n\n"
        f"REFERENCE TIME (AST, UTC+3):\n{now_ast}\n\n"
        f"SNAPSHOT JSON:\n{compact_json}\n"
    )


def write_snapshot(
    output_path: str | Path = "tadawul_snapshot.json",
    watchlist_path: str | Path | None = None,
) -> dict[str, Any]:
    """Fetch Yahoo Finance quotes + intraday bars, attach exit_plan, and write snapshot JSON."""
    items = load_watchlist(watchlist_path)
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    quotes: list[dict[str, Any]] = []

    for item in items:
        yahoo_sym = item.get("yahoo_symbol") or f"{item.get('symbol', '')}.SR"
        quote = fetch_yahoo_quote(yahoo_sym)
        if not quote.get("symbol"):
            quote["symbol"] = item.get("symbol") or yahoo_sym.replace(".SR", "")
        quote["name"] = item.get("name") or quote.get("yahoo_symbol") or yahoo_sym
        if not quote.get("currency"):
            quote["currency"] = "SAR"

        bars = quote.get("bars") or []
        plan = calculate_exit_plan(bars, now_dt=now_utc)
        if plan is not None:
            if not plan.get("entry_time_utc") and quote.get("quote_time_utc"):
                plan["entry_time_utc"] = quote["quote_time_utc"]
            quote["exit_plan"] = plan
            quote["status"] = plan.get("status")
            quote["reason"] = plan.get("reason")

        quotes.append(quote)

    payload: dict[str, Any] = {
        "updated_at_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "flat_by_ast": "14:55 AST",
        "quotes": quotes,
    }
    Path(output_path).write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return payload


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Complete Tadawul watchlist, Yahoo quote, snapshot & full-day target script."
    )
    parser.add_argument("--watchlist", default=None, help="Optional path to watchlist JSON")
    parser.add_argument("--snapshot", default=None, help="Optional snapshot JSON path")
    parser.add_argument(
        "--reference-utc",
        default=None,
        help="Reference UTC timestamp, e.g. 2026-12-30T09:14:00Z",
    )
    parser.add_argument("--output", default=None, help="Optional output file path for compact JSON")
    parser.add_argument("--prompt", action="store_true", help="Print full read-only Claude/Ollama prompt")
    parser.add_argument(
        "--print-watchlist",
        action="store_true",
        help="Print normalized watchlist JSON instead of updating snapshot",
    )
    args = parser.parse_args()

    if args.snapshot and args.reference_utc:
        if args.prompt:
            print(build_claude_prompt(args.snapshot, args.reference_utc))
        else:
            print(compact_snapshot_for_claude(args.snapshot, args.reference_utc, args.output))
    elif args.print_watchlist:
        print(json.dumps(load_watchlist(args.watchlist), indent=2, ensure_ascii=False))
    else:
        snap = write_snapshot(
            output_path=args.output or "tadawul_snapshot.json",
            watchlist_path=args.watchlist,
        )
        print(
            json.dumps(
                {
                    "updated_at_utc": snap["updated_at_utc"],
                    "quote_count": len(snap["quotes"]),
                },
                indent=2,
            )
        )
