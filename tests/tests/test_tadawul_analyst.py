from __future__ import annotations

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
TADAWUL_FACTS_PATH = REPO_ROOT / "trader-analyst" / "tadawul_facts.py"


def _load_tadawul_facts():
    spec = spec_from_file_location("tadawul_facts", TADAWUL_FACTS_PATH)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tadawul_facts = _load_tadawul_facts()


class _FakeResponse:
    def __init__(self, payload: dict[str, Any], status_error: Exception | None = None) -> None:
        self._payload = payload
        self._status_error = status_error

    def raise_for_status(self) -> None:
        if self._status_error is not None:
            raise self._status_error

    def json(self) -> dict[str, Any]:
        return self._payload


class TadawulAnalystTests(unittest.TestCase):
    def test_parses_yahoo_quote_summary_and_formats_summary(self) -> None:
        seen_calls: list[tuple[str, dict[str, Any] | None]] = []

        sample_payload = {
            "quoteSummary": {
                "result": [
                    {
                        "financialData": {
                            "financialCurrency": "SAR",
                            "revenueGrowth": {"raw": 0.1425},
                            "earningsGrowth": {"raw": -0.055},
                            "grossMargins": {"raw": 0.421},
                            "operatingMargins": {"raw": 0.283},
                            "profitMargins": {"raw": 0.214},
                            "returnOnEquity": {"raw": 0.196},
                            "totalCash": {"raw": 12500000000},
                            "totalDebt": {"raw": 8400000000},
                            "debtToEquity": {"raw": 67.2},
                            "freeCashflow": {"raw": 5300000000},
                            "operatingCashflow": {"raw": 7900000000},
                            "currentPrice": {"raw": 27.85},
                            "recommendationKey": "buy",
                            "recommendationMean": {"raw": 1.8},
                            "numberOfAnalystOpinions": {"raw": 14},
                            "targetMeanPrice": {"raw": 31.5},
                            "targetHighPrice": {"raw": 35.0},
                            "targetLowPrice": {"raw": 28.0},
                        },
                        "defaultKeyStatistics": {
                            "forwardPE": {"raw": 13.4},
                            "priceToBook": {"raw": 2.9},
                            "trailingEps": {"raw": 1.92},
                            "forwardEps": {"raw": 2.08},
                        },
                        "summaryDetail": {
                            "currency": "SAR",
                            "regularMarketPrice": {"raw": 27.85},
                            "trailingPE": {"raw": 14.5},
                            "forwardPE": {"raw": 13.4},
                        },
                        "calendarEvents": {
                            "earnings": {
                                "earningsDate": [
                                    {"raw": 1772064000},  # 2026-02-26 UTC
                                ]
                            }
                        },
                        "earningsHistory": {
                            "history": [
                                {
                                    "quarter": "Q3 2025",
                                    "epsActual": {"raw": 0.48},
                                    "epsEstimate": {"raw": 0.45},
                                    "epsDifference": {"raw": 0.03},
                                    "surprisePercent": {"raw": 0.0667},
                                }
                            ]
                        },
                    }
                ],
                "error": None,
            }
        }

        def fake_get(url: str, params: dict[str, Any] | None = None) -> _FakeResponse:
            seen_calls.append((url, params))
            return _FakeResponse(sample_payload)

        report = tadawul_facts.fetch_yahoo_fundamentals(
            "2222.SR",
            symbol="2222",
            name="Saudi Aramco",
            get=fake_get,
        )

        self.assertEqual(len(seen_calls), 1)
        called_url, called_params = seen_calls[0]
        self.assertIn("2222.SR", called_url)
        self.assertIsNotNone(called_params)
        self.assertIn("financialData", called_params["modules"])

        self.assertEqual(report["symbol"], "2222")
        self.assertEqual(report["yahoo_symbol"], "2222.SR")
        self.assertEqual(report["name"], "Saudi Aramco")
        self.assertEqual(report["currency"], "SAR")

        self.assertEqual(report["profitability"]["revenue_growth_pct"], 14.25)
        self.assertEqual(report["profitability"]["earnings_growth_pct"], -5.5)
        self.assertEqual(report["profitability"]["profit_margin_pct"], 21.4)

        self.assertEqual(report["valuation"]["current_price"], 27.85)
        self.assertEqual(report["valuation"]["trailing_pe"], 14.5)
        self.assertEqual(report["valuation"]["forward_pe"], 13.4)

        self.assertEqual(report["analyst_view"]["recommendation_key"], "buy")
        self.assertEqual(report["analyst_view"]["target_mean"], 31.5)
        self.assertEqual(report["analyst_view"]["next_earnings_dates"], ["2026-02-26"])

        self.assertEqual(len(report["recent_earnings_quarters"]), 1)
        self.assertEqual(report["recent_earnings_quarters"][0]["quarter"], "Q3 2025")
        self.assertEqual(report["recent_earnings_quarters"][0]["eps_actual"], 0.48)

        summary_text = tadawul_facts.summarize_tadawul_analyst(report)
        self.assertIn("2222 (2222.SR)", summary_text)
        self.assertIn("Saudi Aramco", summary_text)
        self.assertIn("27.85 SAR", summary_text)
        self.assertIn("31.50 SAR", summary_text)
        self.assertIn("2026-02-26", summary_text)

    def test_empty_result_raises_value_error(self) -> None:
        empty_payload = {"quoteSummary": {"result": [], "error": None}}

        def fake_get(url: str, params: dict[str, Any] | None = None) -> _FakeResponse:
            return _FakeResponse(empty_payload)

        with self.assertRaisesRegex(ValueError, "no fundamentals data"):
            tadawul_facts.fetch_yahoo_fundamentals("4020.SR", get=fake_get)

    def test_quote_summary_error_field_raises_value_error(self) -> None:
        err_payload = {
            "quoteSummary": {
                "result": None,
                "error": {"code": "Not Found", "description": "Quote not found"},
            }
        }

        def fake_get(url: str, params: dict[str, Any] | None = None) -> _FakeResponse:
            return _FakeResponse(err_payload)

        with self.assertRaisesRegex(ValueError, "Quote not found"):
            tadawul_facts.fetch_yahoo_fundamentals("9999.SR", get=fake_get)

    def test_http_error_propagates(self) -> None:
        def fake_get(url: str, params: dict[str, Any] | None = None) -> _FakeResponse:
            return _FakeResponse({}, status_error=RuntimeError("503 Service Unavailable"))

        with self.assertRaisesRegex(RuntimeError, "503 Service Unavailable"):
            tadawul_facts.fetch_yahoo_fundamentals("1120.SR", get=fake_get)


if __name__ == "__main__":
    unittest.main()
