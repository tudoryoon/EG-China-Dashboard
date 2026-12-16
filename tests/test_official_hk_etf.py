from importlib.util import find_spec
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from official_hk_etf import HKEXDaily, report_url


def report(day, quote, sales):
    return (f"DATE: {day} DEC 2026\n"
            f'<a name = "quotations">QUOTATIONS</a>\n{quote}\n'
            f'<a name = "sales_all">SALES RECORDS FOR ALL STOCKS</a>\n{sales}\n'
            '<a name = "sales_over">SALES RECORDS OVER $500,000</a>').encode()


PRIOR = report(14, "  2820 GX CN BIOTECH    HKD   70.16    74.90    70.54    891\n"
                   "                              70.54    70.34    70.26    62,755",
               " 2820 GX CN BIOTECH    < >[ 50-70.26 300-70.40 D41-70.40 400-70.46 ]")
TARGET = report(15, "  2820 GX CN BIOTECH    HKD   70.54    70.00    69.14    1,200\n"
                    "                              69.22    69.10    69.02    82,918\n"
                    "* 3033 CSOP HS TECH     HKD    3.556    3.524    3.538   2,986,482,239\n"
                    "                               3.52     3.52     3.498   10,505,519,795",
                " 2820 GX CN BIOTECH    < >[ D28-70.68 50-69.14 150-69.02 ]\n"
                " 3033 CSOP HS TECH     < 91,800-3.506 >[ 13,800-3.506 ]")
DAY = "2026-12-15"
SYMBOL = "2820.HK"


class DailyQuotes(unittest.TestCase):
    def setUp(self):
        self.files = {report_url("2026-12-14"): PRIOR, report_url(DAY): TARGET}
        self.get = Mock(side_effect=lambda url: SimpleNamespace(content=self.files[url]))
        self.rs = {"historyDates": ["2026-12-14", DAY],
                   "rows": [{"ticker": SYMBOL, "assetType": "ETF", "name": "Global X China Biotech ETF",
                             "currency": "HKD", "price": 70.54, "asOfDate": "2026-12-14",
                             "priceSource": {"provider": "Eastmoney", "secid": "116.02820"}}],
                   "histories": {SYMBOL: {"price": [70.54, None], "volume": [891, None],
                                          "open": [70.26, None], "low": [70.26, None], "high": [70.54, None]}}}
        self.daily = HKEXDaily(self.rs, self.get)
        self.cache = Mock()
        self.cache.read_text.side_effect = FileNotFoundError

    def test_separate_close_and_high_and_share_one_daily_report(self):
        prior, bar = self.daily.quote(SYMBOL, DAY)
        self.assertEqual(prior, 70.54)
        self.assertEqual((bar["open"], bar["high"], bar["low"], bar["close"], bar["volume"]),
                         (69.14, 69.14, 69.02, 69.22, 1200))
        _, other = self.daily.quote("3033.HK", DAY)
        self.assertEqual((other["open"], other["volume"]), (3.506, 2986482239))
        self.get.assert_called_once_with("https://www.hkex.com.hk/eng/stat/smstat/dayquot/d261215e.htm")

    def test_below_low_close_also_requires_bid_ask_support(self):
        self.files[report_url(DAY)] = TARGET.replace(b"69.22    69.10", b"69.00    68.98")
        self.assertEqual(self.daily.quote(SYMBOL, DAY)[1]["close"], 69)

    def test_reject_wrong_date_counter_identity_currency_volume_or_unconfirmed_close(self):
        for old, new in [(b"15 DEC", b"14 DEC"), (b"2820", b"9820"), (b"HKD", b"USD"),
                         (b"BIOTECH", b"OTHER"), (b"1,200", b"0"), (b"69.22", b"71.00"),
                         (b"69.22", b"nan"), (b"69.02", b"69.30"), (b"50-69.14", b"Y50-69.14X")]:
            with self.subTest(new=new), self.assertRaises(ValueError):
                self.files[report_url(DAY)] = TARGET.replace(old, new).replace(b"150-69.02", b"D150-69.02")
                HKEXDaily(self.rs, self.get).quote(SYMBOL, DAY)

    @unittest.skipUnless(find_spec("exchange_calendars"), "Collector dependencies required")
    def test_missing_cache_uses_verified_publication_and_replaces_stale_null(self):
        data = self.daily.history(SYMBOL, DAY, self.cache)
        self.assertEqual([r["rawClose"] for r in data["records"]], [70.54, 69.22])
        self.assertEqual(data["priceSource"]["closeOutsideSessionRangeDates"], [DAY])
        self.assertEqual(data["priceSource"]["currentSessionSource"], report_url(DAY))
        self.assertIsNone(self.rs["histories"][SYMBOL]["price"][-1])

    @unittest.skipUnless(find_spec("exchange_calendars"), "Collector dependencies required")
    def test_reject_mismatched_anchor_and_adjustment_break(self):
        self.rs["histories"][SYMBOL]["volume"][0] = 892
        with self.assertRaisesRegex(ValueError, "close/volume mismatch"):
            self.daily.history(SYMBOL, DAY, self.cache)
        self.rs["histories"][SYMBOL]["volume"][0] = 891
        self.files[report_url(DAY)] = TARGET.replace(b"70.54", b"35.27")
        with self.assertRaisesRegex(ValueError, "previous close mismatch"):
            self.daily.history(SYMBOL, DAY, self.cache)

    @unittest.skipUnless(find_spec("exchange_calendars"), "Collector dependencies required")
    def test_contiguous_repair_includes_intermediate_session_without_forward_fill(self):
        self.files[report_url("2026-12-16")] = TARGET.replace(b"15 DEC", b"16 DEC").replace(
            b"70.54", b"69.22").replace(b"69.22    69.10", b"69.12    69.10")
        data = self.daily.history(SYMBOL, "2026-12-16", self.cache)
        self.assertEqual([r["close"] for r in data["records"]], [70.54, 69.22, 69.12])
        self.assertEqual(data["priceSource"]["closeOutsideSessionRangeDates"], [DAY])
        del self.files[report_url(DAY)]
        with self.assertRaises(KeyError):
            HKEXDaily(self.rs, self.get).history(SYMBOL, "2026-12-16", self.cache)

    @unittest.skipUnless(find_spec("yfinance") and find_spec("exchange_calendars"), "Collector dependencies required")
    def test_collection_uses_hkex_when_all_primary_sources_fail(self):
        import update_asia_screening as collector
        import pandas as pd
        dates = pd.bdate_range(end="2026-12-14", periods=400).strftime("%Y-%m-%d").tolist()
        self.rs["historyDates"] = dates
        for k, values in self.rs["histories"][SYMBOL].items():
            self.rs["histories"][SYMBOL][k] = [values[0]] * len(dates)
        with patch.object(collector, "completed_session", return_value=DAY), \
             patch.object(collector, "CACHE", new=Path("unused")), \
             patch.object(collector, "tencent_history", side_effect=ValueError("Unavailable")), \
             patch.object(collector, "eastmoney_etf_chart", side_effect=ValueError("Unavailable")), \
             patch.object(collector, "write_json") as write:
            data = collector.etf_chart(SYMBOL, self.daily)
        self.assertEqual(data["records"][-1]["close"], 69.22)
        write.assert_called_once_with(Path("unused/2820.HK.json"), data)
