from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any, Dict, Optional
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
SNAPSHOT_SCRIPT_PATH = REPO_ROOT / "trader-analyst" / "tadawul_snapshot.py"


def _load_snapshot_module() -> Any:
    spec = spec_from_file_location("tadawul_snapshot", SNAPSHOT_SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise ImportError("Could not load {0}".format(SNAPSHOT_SCRIPT_PATH))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tadawul_snapshot = _load_snapshot_module()
build_tadawul_snapshot = tadawul_snapshot.build_tadawul_snapshot


class _FakeResponse:
    def __init__(
        self,
        payload: Dict[str, Any],
        status_error: Optional[Exception] = None,
    ) -> None:
        self._payload = payload
        self._status_error = status_error

    def raise_for_status(self) -> None:
        if self._status_error is not None:
            raise self._status_error

    def json(self) -> Dict[str, Any]:
        return self._payload


def _quote_payload(price: float, epoch_ts: int = 1798442700) -> Dict[str, Any]:
    """Minimal Yahoo chart v8 payload with SAR currency and exchange timestamp."""
    return {
        "chart": {
            "result": [
                {
                    "meta": {
                        "currency": "SAR",
                        "regularMarketPrice": price,
                        "regularMarketTime": epoch_ts,
                    }
                }
            ]
        }
    }


def _fundamentals_payload(
    rev_growth: float = 0.12,
    trailing_pe: float = 14.5,
    rec_key: str = "buy",
) -> Dict[str, Any]:
    """Minimal Yahoo quoteSummary v10 payload for tadawul_facts."""
    return {
        "quoteSummary": {
            "result": [
                {
                    "financialData": {
                        "financialCurrency": "SAR",
                        "revenueGrowth": {"raw": rev_growth},
                        "recommendationKey": rec_key,
                    },
                    "defaultKeyStatistics": {},
                    "summaryDetail": {
                        "currency": "SAR",
                        "trailingPE": {"raw": trailing_pe},
                    },
                    "calendarEvents": {},
                    "earningsHistory": {"history": []},
                }
            ],
            "error": None,
        }
    }


class TadawulSnapshotTests(unittest.TestCase):
    def test_include_fundamentals_false_skips_fundamentals_calls(self) -> None:
        fund_calls = []  # type: list[str]

        def fake_quote_get(
            url: str,
            params: Optional[Dict[str, Any]] = None,
        ) -> _FakeResponse:
            return _FakeResponse(_quote_payload(13.82))

        def fake_fund_get(
            url: str,
            params: Optional[Dict[str, Any]] = None,
        ) -> _FakeResponse:
            fund_calls.append(url)
            return _FakeResponse(_fundamentals_payload())

        watchlist = [
            {
                "symbol": "4020",
                "yahoo_symbol": "4020.SR",
                "name": "Saudi Real Estate",
            },
        ]

        snapshot = build_tadawul_snapshot(
            watchlist=watchlist,
            now_utc="2026-12-28T07:25:00Z",
            include_fundamentals=False,
            get_quote=fake_quote_get,
            get_fundamentals=fake_fund_get,
        )

        self.assertEqual(snapshot["count"], 1)
        self.assertFalse(snapshot["includes_fundamentals"])
        self.assertEqual(fund_calls, [])

        item = snapshot["items"][0]
        self.assertEqual(item["symbol"], "4020")
        self.assertEqual(item["price"], 13.82)
        self.assertEqual(item["currency"], "SAR")
        self.assertNotIn("fundamentals", item)
        self.assertNotIn("fundamentals_error", item)

    def test_include_fundamentals_true_attaches_yahoo_fundamentals(self) -> None:
        def fake_quote_get(
            url: str,
            params: Optional[Dict[str, Any]] = None,
        ) -> _FakeResponse:
            return _FakeResponse(_quote_payload(27.85))

        def fake_fund_get(
            url: str,
            params: Optional[Dict[str, Any]] = None,
        ) -> _FakeResponse:
            return _FakeResponse(
                _fundamentals_payload(rev_growth=0.1425, trailing_pe=14.5)
            )

        watchlist = [
            {
                "symbol": "2222",
                "yahoo_symbol": "2222.SR",
                "name": "Saudi Aramco",
            },
        ]

        snapshot = build_tadawul_snapshot(
            watchlist=watchlist,
            now_utc="2026-12-28T07:25:00Z",
            include_fundamentals=True,
            get_quote=fake_quote_get,
            get_fundamentals=fake_fund_get,
        )

        self.assertEqual(snapshot["count"], 1)
        self.assertTrue(snapshot["includes_fundamentals"])

        item = snapshot["items"][0]
        self.assertEqual(item["price"], 27.85)
        self.assertIn("fundamentals", item)
        self.assertNotIn("fundamentals_error", item)

        fund = item["fundamentals"]
        self.assertEqual(fund["symbol"], "2222")
        self.assertEqual(fund["profitability"]["revenue_growth_pct"], 14.25)
        self.assertEqual(fund["valuation"]["trailing_pe"], 14.5)
        self.assertEqual(fund["analyst_view"]["recommendation_key"], "buy")

    def test_per_symbol_fundamentals_error_does_not_fail_snapshot(self) -> None:
        def fake_quote_get(
            url: str,
            params: Optional[Dict[str, Any]] = None,
        ) -> _FakeResponse:
            price = 27.85 if "2222.SR" in url else 13.82
            return _FakeResponse(_quote_payload(price))

        def fake_fund_get(
            url: str,
            params: Optional[Dict[str, Any]] = None,
        ) -> _FakeResponse:
            if "4020.SR" in url:
                return _FakeResponse(
                    {},
                    status_error=RuntimeError("503 Service Unavailable"),
                )
            return _FakeResponse(
                _fundamentals_payload(rev_growth=0.10, trailing_pe=12.0)
            )

        watchlist = [
            {
                "symbol": "2222",
                "yahoo_symbol": "2222.SR",
                "name": "Saudi Aramco",
            },
            {
                "symbol": "4020",
                "yahoo_symbol": "4020.SR",
                "name": "Saudi Real Estate",
            },
        ]

        snapshot = build_tadawul_snapshot(
            watchlist=watchlist,
            now_utc="2026-12-28T07:25:00Z",
            include_fundamentals=True,
            get_quote=fake_quote_get,
            get_fundamentals=fake_fund_get,
        )

        self.assertEqual(snapshot["count"], 2)
        ok_item, err_item = snapshot["items"]

        # First symbol keeps both quote and fundamentals
        self.assertEqual(ok_item["symbol"], "2222")
        self.assertEqual(ok_item["price"], 27.85)
        self.assertIsNotNone(ok_item["fundamentals"])
        self.assertNotIn("fundamentals_error", ok_item)

        # Second symbol keeps its quote and records fundamentals_error without crashing
        self.assertEqual(err_item["symbol"], "4020")
        self.assertEqual(err_item["price"], 13.82)
        self.assertIsNone(err_item["fundamentals"])
        self.assertIn("503 Service Unavailable", err_item["fundamentals_error"])


if __name__ == "__main__":
    unittest.main()
