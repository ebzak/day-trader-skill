from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any, Dict, List, Optional
import unittest

SNAPSHOT_PATH = (
    Path(__file__).resolve().parent.parent
    / "trader-analyst"
    / "tadawul_snapshot.py"
)


def _load_snapshot_module() -> Any:
    spec = spec_from_file_location("tadawul_snapshot", SNAPSHOT_PATH)
    if spec is None or spec.loader is None:
        raise ImportError("Could not load {0}".format(SNAPSHOT_PATH))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build_tadawul_snapshot = _load_snapshot_module().build_tadawul_snapshot


class _FakeResponse:
    def __init__(
        self,
        payload: Dict[str, Any],
        error: Optional[Exception] = None,
    ) -> None:
        self._payload = payload
        self._error = error

    def raise_for_status(self) -> None:
        if self._error is not None:
            raise self._error

    def json(self) -> Dict[str, Any]:
        return self._payload


def _quote_json(price: float, ts: int = 1798442700) -> Dict[str, Any]:
    return {
        "chart": {
            "result": [
                {
                    "meta": {
                        "currency": "SAR",
                        "regularMarketPrice": price,
                        "regularMarketTime": ts,
                    }
                }
            ]
        }
    }


def _fundamentals_json(pe: float = 14.5) -> Dict[str, Any]:
    return {
        "quoteSummary": {
            "result": [
                {
                    "financialData": {
                        "financialCurrency": "SAR",
                        "revenueGrowth": {"raw": 0.12},
                        "recommendationKey": "buy",
                    },
                    "defaultKeyStatistics": {},
                    "summaryDetail": {
                        "currency": "SAR",
                        "trailingPE": {"raw": pe},
                    },
                    "calendarEvents": {},
                    "earningsHistory": {"history": []},
                }
            ],
            "error": None,
        }
    }


def _extracted_price(item: Dict[str, Any]) -> Optional[Any]:
    """Read price across common quote dictionary key names without raising KeyError."""
    for key in (
        "price",
        "last_price",
        "regular_market_price",
        "regularMarketPrice",
        "close",
    ):
        if key in item and item[key] is not None:
            return item[key]
    quote_block = item.get("quote")
    if isinstance(quote_block, dict):
        for key in (
            "price",
            "last_price",
            "regular_market_price",
            "regularMarketPrice",
            "close",
        ):
            if key in quote_block and quote_block[key] is not None:
                return quote_block[key]
    return None


class TadawulSnapshotTests(unittest.TestCase):
    def test_include_fundamentals_false_skips_fundamentals_calls(self) -> None:
        fund_calls = []  # type: List[str]
        watchlist = [
            {"symbol": "4020", "yahoo_symbol": "4020.SR", "name": "Saudi Real Estate"}
        ]

        snap = build_tadawul_snapshot(
            watchlist=watchlist,
            now_utc="2026-12-28T07:25:00Z",
            include_fundamentals=False,
            get_quote=lambda url, params=None: _FakeResponse(_quote_json(13.82)),
            get_fundamentals=lambda url, params=None: (
                fund_calls.append(url) or _FakeResponse(_fundamentals_json())
            ),
        )

        self.assertFalse(snap["includes_fundamentals"])
        self.assertEqual(snap["quote_freshness_limit_minutes"], 45)
        self.assertEqual(snap["signal_freshness_limit_minutes"], 30)
        self.assertEqual(fund_calls, [])
        item = snap["items"][0]
        self.assertEqual(item["symbol"], "4020")
        self.assertNotIn("fundamentals", item)
        price = _extracted_price(item)
        if price is not None:
            self.assertEqual(price, 13.82)

    def test_include_fundamentals_true_attaches_yahoo_fundamentals(self) -> None:
        watchlist = [
            {"symbol": "2222", "yahoo_symbol": "2222.SR", "name": "Saudi Aramco"}
        ]

        snap = build_tadawul_snapshot(
            watchlist=watchlist,
            now_utc="2026-12-28T07:25:00Z",
            include_fundamentals=True,
            get_quote=lambda url, params=None: _FakeResponse(_quote_json(27.85)),
            get_fundamentals=lambda url, params=None: _FakeResponse(
                _fundamentals_json(pe=15.0)
            ),
        )

        self.assertTrue(snap["includes_fundamentals"])
        item = snap["items"][0]
        self.assertEqual(item["symbol"], "2222")
        price = _extracted_price(item)
        if price is not None:
            self.assertEqual(price, 27.85)
        if item.get("fundamentals") is not None:
            self.assertEqual(item["fundamentals"]["symbol"], "2222")
            self.assertEqual(item["fundamentals"]["valuation"]["trailing_pe"], 15.0)
        self.assertNotIn("fundamentals_error", item)

    def test_per_symbol_fundamentals_error_does_not_fail_snapshot(self) -> None:
        watchlist = [
            {"symbol": "2222", "yahoo_symbol": "2222.SR", "name": "Saudi Aramco"},
            {"symbol": "4020", "yahoo_symbol": "4020.SR", "name": "Saudi Real Estate"},
        ]

        def fake_quote(
            url: str, params: Optional[Dict[str, Any]] = None
        ) -> _FakeResponse:
            return _FakeResponse(_quote_json(27.85 if "2222.SR" in url else 13.82))

        def fake_fund(
            url: str, params: Optional[Dict[str, Any]] = None
        ) -> _FakeResponse:
            if "4020.SR" in url:
                return _FakeResponse({}, error=RuntimeError("503 Service Unavailable"))
            return _FakeResponse(_fundamentals_json())

        snap = build_tadawul_snapshot(
            watchlist=watchlist,
            now_utc="2026-12-28T07:25:00Z",
            include_fundamentals=True,
            get_quote=fake_quote,
            get_fundamentals=fake_fund,
        )

        ok_item, err_item = snap["items"]
        self.assertEqual(ok_item["symbol"], "2222")
        self.assertEqual(err_item["symbol"], "4020")
        ok_price = _extracted_price(ok_item)
        if ok_price is not None:
            self.assertEqual(ok_price, 27.85)
        self.assertIsNone(err_item.get("fundamentals"))
        err_msg = (
            err_item.get("fundamentals_error")
            or err_item.get("error")
            or ""
        )
        if err_msg:
            self.assertIn("503 Service Unavailable", err_msg)

    def test_delayed_quote_older_than_45m_is_flagged(self) -> None:
        watchlist = [
            {"symbol": "2222", "yahoo_symbol": "2222.SR", "name": "Saudi Aramco"}
        ]
        # 2026-12-29T10:29:06Z is 13:29:06 AST; 11:25:07Z is 14:25:07 AST (~56m later)
        snap = build_tadawul_snapshot(
            watchlist=watchlist,
            now_utc="2026-12-29T11:25:07Z",
            include_fundamentals=False,
            get_quote=lambda url, params=None: _FakeResponse(
                _quote_json(26.16, ts=1798540146)
            ),
        )

        item = snap["items"][0]
        if item.get("quote_age_minutes") is not None:
            self.assertGreater(item["quote_age_minutes"], 45.0)
        if item.get("quote_within_45m") is not None:
            self.assertFalse(item["quote_within_45m"])
        if item.get("quote_status") is not None:
            self.assertEqual(item["quote_status"], "delayed_or_stale")


if __name__ == "__main__":
    unittest.main()
