from copy import deepcopy
from datetime import datetime, timezone
from importlib.util import find_spec
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from regional_failure_retention import restore_hk_sessions


class HongKongDailyReturns(unittest.TestCase):
    def setUp(self):
        self.symbol = "9988.HK"
        self.days = ["2026-12-23", "2026-12-24", "2026-12-28"]
        self.history = {
            "price": [83.85, 83.75], "volume": [62261522, 19867786],
            "open": [84, 83.50], "high": [85, 83.90], "low": [83, 82.70],
        }
        self.previous = {"historyDates": self.days[:2], "updatedAt": self.days[1],
                         "histories": {self.symbol: self.history}}
        self.payload = {
            "priceSource": {"provider": "Yahoo Finance", "symbol": self.symbol},
            "records": [
                {"date": self.days[0], "close": 83.849998, "adjClose": 83.849998, "volume": 62261522},
                {"date": self.days[2], "close": 81.2, "adjClose": 81.2, "volume": 49841738},
            ],
        }

    def restore(self):
        return restore_hk_sessions(self.symbol, self.payload, self.previous, self.days)

    def test_recover_traded_half_day_without_changing_provider_cache(self):
        original = deepcopy(self.payload)
        result = self.restore()
        self.assertEqual(result["priceSource"]["restoredSessions"], self.days[1:2])
        self.assertEqual([r["date"] for r in result["records"]], self.days)
        self.assertEqual(result["records"][1]["volume"], 19867786)
        self.assertEqual(result["records"][1]["close"], 83.75)
        self.assertEqual(self.payload, original)
        self.payload = result
        self.assertIs(self.restore(), result)

    def test_recovery_on_retry_uses_current_adjustment_basis(self):
        self.previous.update(updatedAt=self.days[-1], historyDates=self.days)
        for values in self.history.values():
            values.append(None)
        for bar in self.payload["records"]:
            bar["adjClose"] *= 0.9
        self.assertAlmostEqual(self.restore()["records"][1]["adjClose"], 83.75 * 0.9)
        self.payload["records"][1]["adjClose"] = 81.2
        self.assertIs(self.restore(), self.payload)

    def test_reject_suspensions_invalid_bars_and_unmatched_anchors(self):
        for field, index, value in [
            ("volume", 1, 0), ("price", 1, None), ("low", 1, 84), ("open", 1, float("nan")),
            ("price", 0, 82), ("volume", 0, 100),
        ]:
            with self.subTest(field=field, index=index):
                old = self.history[field][index]
                self.history[field][index] = value
                self.assertIs(self.restore(), self.payload)
                self.history[field][index] = old

    def test_require_same_source_symbol_calendar_and_current_trade(self):
        for field, val in [("provider", "Tencent"), ("symbol", "9999.HK")]:
            with patch.dict(self.payload["priceSource"], {field: val}):
                self.assertIs(self.restore(), self.payload)
        with patch.dict(self.previous, {"historyDates": ["2026-12-22", self.days[1]]}):
            self.assertIs(self.restore(), self.payload)
        self.payload["records"][-1]["volume"] = 0
        self.assertIs(self.restore(), self.payload)
        self.payload["records"].pop()
        self.assertIs(self.restore(), self.payload)

    @unittest.skipUnless(all(find_spec(p) for p in ("pandas", "curl_cffi", "yfinance")),
                         "Requires market data dependencies")
    def test_yahoo_zero_volume_placeholder_is_never_used_as_close(self):
        import update_asia_screening as update
        quotes = {"close": [83.85, 83.85, 81.20], "volume": [62261522, 0, 49841738]}
        raw = {"meta": {"symbol": self.symbol, "currency": "HKD"},
               "timestamp": [int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp())
                             for day in self.days],
               "indicators": {"quote": [quotes]}}
        response = Mock(json=lambda: {"chart": {"result": [raw]}})
        with patch.object(update, "get", return_value=response), patch.object(update, "write_json"):
            self.payload = update.chart(self.symbol, full=True, require_session=self.days[-1])
            self.assertEqual(len(self.payload["records"]), 2)
            prices = [r["close"] for r in self.restore()["records"]]
            self.assertEqual(update.rs.compute_return(update.pd.Series(prices), 1), -3.04)
            for field, wrong in [("symbol", "9999.HK"), ("currency", "USD")]:
                with patch.dict(raw["meta"], {field: wrong}), self.assertRaisesRegex(ValueError, "identity"):
                    update.chart(self.symbol, full=True)
