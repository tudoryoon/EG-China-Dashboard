"""Extend a verified HKD ETF series using HKEX daily quotations and sales."""
from datetime import date
import json
import math
import re
from threading import Lock

from regional_supplements import ETF_SECIDS


HK_ETFS = {"2820.HK": "GX CN BIOTECH", "3033.HK": "CSOP HS TECH", "3109.HK": "CSOP STAR 50"}
URL = "https://www.hkex.com.hk/eng/stat/smstat/dayquot/d{}e.htm"
MAX_SESSIONS = 8


def report_url(day):
    return URL.format(date.fromisoformat(day).strftime("%y%m%d"))


def _extract(content, day):
    text = content.decode("latin1").replace("\r", "")
    target = date.fromisoformat(day)
    month = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()[target.month - 1]
    if not re.search(rf"DATE:\s+0?{target.day} {month} {target.year}\b", text[:3000]):
        raise ValueError(f"Wrong HKEX report date for {day}")
    _, body = text.split('<a name = "quotations">')
    quotes, sales = body.split('<a name = "sales_all">')
    sales, _ = sales.split('<a name = "sales_over">', 1)
    # Discard the large market-wide report after extracting the tracked rows.
    result = {}
    for symbol, name in HK_ETFS.items():
        identity = rf"^[ *]*{symbol[:4]} +{re.escape(name)} +"
        rows = re.findall(identity + r"HKD +(.+)\n +(.+)$", quotes, re.M)
        trades = re.findall(identity + r"(<[^\n]*(?:\n {20,}[^\n]*)*)", sales, re.M)
        result[symbol] = (rows, trades)
    return result


def _quote(report, symbol, day):
    rows, trades = report[symbol]
    if len(rows) != 1 or len(trades) != 1:
        raise ValueError(f"Missing or duplicate HKEX record: {symbol} {day}")
    top, bottom = rows[0]
    prior, ask, high, shares = top.split()
    close, bid, low, turnover = bottom.split()
    prior, high, close, low = map(float, (prior, high, close, low))
    volume = int(shares.replace(",", ""))
    # Only unmarked matched sales count. In particular, skip D (odd lot),
    # U and Y (direct) trades, which can be outside the published range.
    first = re.search(r"(?:^|\s)[1-9][\d,]*-(\d+(?:\.\d+)?)(?=\s|$)", trades[0])
    if not first:
        raise ValueError(f"No HKEX opening match: {symbol} {day}")
    opening = float(first[1])
    values = (prior, opening, high, low, close, volume, float(turnover.replace(",", "")))
    if not all(math.isfinite(x) and x > 0 for x in values) or not low <= opening <= high:
        raise ValueError(f"Invalid HKEX prices or volume: {symbol} {day}")
    # HKEX may use a nominal reference close without an auction match.
    # High and low describe matched trades. Preserve both independent fields.
    if not low <= close <= high:
        bid, ask = float(bid), float(ask)
        if not (0 < bid <= close <= ask and math.isfinite(ask)):
            raise ValueError(f"Unconfirmed HKEX closing price: {symbol} {day}")
    return prior, dict(date=day, open=opening, high=high, low=low, close=close,
                       rawClose=close, adjClose=close, volume=volume)


class HKEXDaily:
    def __init__(self, rs, get):
        self.rs = rs
        self.get = get
        self.reports = {}
        self.lock = Lock()

    def quote(self, symbol, day):
        with self.lock:
            if day not in self.reports:
                self.reports[day] = _extract(self.get(report_url(day)).content, day)
        return _quote(self.reports[day], symbol, day)

    def history(self, symbol, expected, cache_path):
        import exchange_calendars as calendars

        row, = [r for r in self.rs["rows"] if r["ticker"] == symbol]
        source = dict(row["priceSource"])
        if (row["assetType"] != "ETF" or row["currency"] != "HKD" or
                not (source.get("provider") == "Tencent" and source.get("symbol") == "hk0" + symbol[:4]
                     or source.get("provider") == "Eastmoney" and source.get("secid") == ETF_SECIDS[symbol])):
            raise ValueError(f"Unverified HKD history: {symbol}")
        previous = row["asOfDate"]
        calendar = calendars.get_calendar("XHKG")
        days = [s.date().isoformat() for s in calendar.sessions_in_range(previous, expected)]
        if not 2 <= len(days) <= MAX_SESSIONS + 1 or days[0] != previous or days[-1] != expected:
            raise ValueError(f"Invalid HKEX session interval: {previous} to {expected}")
        _, anchor = self.quote(symbol, previous)
        dates = self.rs["historyDates"]
        h = self.rs["histories"][symbol]
        i = dates.index(previous)
        if (dates != sorted(set(dates)) or any(v is not None for v in h["price"][i + 1:]) or
                row["price"] != anchor["close"] or h["price"][i] != anchor["close"] or
                h["volume"][i] != anchor["volume"]):
            raise ValueError(f"HKEX published close/volume mismatch: {symbol} {previous}")
        # CI caches may predate a manual repair. Published OHLC is adjusted.
        # Restore rawClose only where the exchange actually verified it.
        records = [dict(date=day, close=h["price"][j], adjClose=h["price"][j],
                        open=h["open"][j], high=h["high"][j], low=h["low"][j], volume=h["volume"][j])
                   for j, day in enumerate(dates[:i + 1]) if h["price"][j] is not None]
        records[-1]["rawClose"] = anchor["close"]
        try:
            cached = json.loads(cache_path.read_text(encoding="utf8"))
            last = cached["records"][-1]
            overlap = cached["records"][-len(records):]
            if (cached["priceSource"] == source and last["date"] == previous
                    and last["rawClose"] == last["close"] == last["adjClose"] == anchor["close"]
                    and len(overlap) == len(records)
                    and all(all(old[k] == v for k, v in published.items())
                            for old, published in zip(overlap, records))):
                cached_dates = [bar["date"] for bar in cached["records"]]
                if cached_dates == sorted(set(cached_dates)):
                    records = cached["records"]
        except (OSError, ValueError, IndexError, KeyError, TypeError):
            pass
        outside = list(source.get("closeOutsideSessionRangeDates", []))
        for day in days[1:]:
            prior, bar = self.quote(symbol, day)
            if prior != records[-1]["close"]:
                raise ValueError(f"HKEX previous close mismatch: {symbol} {day}")
            if not bar["low"] <= bar["close"] <= bar["high"]:
                outside.append(day)
            records.append(bar)
        source.update(currentSessionSource=report_url(expected),
                      currentSessionBasis="HKEX official close and matched trades, verified previous close and volume",
                      closeOutsideSessionRangeDates=outside)
        return {"name": row["name"], "records": records, "priceSource": source}
