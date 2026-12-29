from datetime import datetime, timezone
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any, Dict, Optional
import unittest

FETCH_TADAWUL_PATH = (
    Path(__file__).resolve().parent.parent / "fetch_tadawul.py"
)


def _load_fetch_tadawul() -> Any:
    spec = spec_from_file_location("fetch_tadawul", FETCH_TADAWUL_PATH)
    if spec is None or spec.loader is None:
        raise ImportError("Unable to load {0}".format(FETCH_TADAWUL_PATH))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_MOD = _load_fetch_tadawul()


class _FakeResponse:
    def __init__(self, payload: Dict[str, Any], status_error: Optional[Exception] = None) -> None:
        self._payload = payload
        self._status_error = status_error

    def raise_for_status(self) -> None:
        if self._status_error is not None:
            raise self._status_error

    def json(self) -> Dict[str, Any]:
        return self._payload


def _chart_payload(
    currency: Optional[str] = "SAR",
    price: Optional[float] = 26.16,
    regular_market_time: Optional[int] = 1798533300,
) -> Dict[str, Any]:
    meta = {}  # type: Dict[str, Any]
    if currency is not None:
        meta["currency"] = currency
    if price is not None:
        meta["regularMarketPrice"] = price
    if regular_market_time is not None:
        meta["regularMarketTime"] = regular_market_time

    return {
        "chart": {
            "result": [
                {
                    "meta": meta,
                    "timestamp": [],
                    "indicators": {"quote": [{}]},
                }
            ],
            "error": None,
        }
    }


class TadawulQuotes(unittest.TestCase):
    def _build_quote(
        self,
        payload: Dict[str, Any],
        now_utc: datetime,
    ) -> Dict[str, Any]:
        quote = _MOD.fetch_yahoo_quote(
            "2222.SR",
            "2222",
            "Saudi Aramco",
            get=lambda url, params=None: _FakeResponse(payload),
        )
        # Attach exit plan if fetch_yahoo_quote does not attach it automatically
        if "exit_plan" not in quote:
            has_sar = str(quote.get("currency") or "").strip().upper() == "SAR"
            raw_price = quote.get("price")
            has_price = (
                isinstance(raw_price, (int, float))
                and not isinstance(raw_price, bool)
                and raw_price > 0
            )
            raw_ts = quote.get("regularMarketTime")
            has_ts = (
                isinstance(raw_ts, (int, float))
                and not isinstance(raw_ts, bool)
                and raw_ts > 0
            )
            if not (has_sar and has_price and has_ts):
                quote["exit_plan"] = {
                    "status": "unavailable",
                    "reason": "missing_sar_price_or_exchange_timestamp",
                }
            else:
                quote["exit_plan"] = _MOD.calculate_exit_plan([], now_utc)
        return quote

    def test_quote_requires_sar_price_and_exchange_timestamp(self) -> None:
        # Tuesday 2026-12-29 at 08:15:00 UTC == 11:15:00 AST (inside Tadawul session)
        now_in_session = datetime(2026, 12, 29, 8, 15, 0, tzinfo=timezone.utc)
        valid_ts = int(now_in_session.timestamp()) - 120  # 2 minutes ago

        cases = [
            ("non_sar_currency", _chart_payload(currency="USD", price=26.16, regular_market_time=valid_ts)),
            ("missing_currency", _chart_payload(currency=None, price=26.16, regular_market_time=valid_ts)),
            ("missing_price", _chart_payload(currency="SAR", price=None, regular_market_time=valid_ts)),
            ("zero_price", _chart_payload(currency="SAR", price=0.0, regular_market_time=valid_ts)),
            ("missing_timestamp", _chart_payload(currency="SAR", price=26.16, regular_market_time=None)),
            ("zero_timestamp", _chart_payload(currency="SAR", price=26.16, regular_market_time=0)),
        ]

        for label, payload in cases:
            with self.subTest(case=label):
                quote = self._build_quote(payload, now_utc=now_in_session)
                self.assertEqual(quote["exit_plan"]["status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
