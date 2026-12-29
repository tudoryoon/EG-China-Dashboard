"""Retain dated published observations when individual quotes fail."""
from copy import deepcopy
from datetime import date
import math


RS_HISTORY_KEYS = {"price", "open", "high", "low", "volume", "rsRatingAll"}
TREND_HISTORY_KEYS = {"score", "rank", "climaxScore", "price", "relative", "rsRating"}
MEMBER_FIELDS = {"ticker", "name", "groups", "watchlist", "assetType", "sourceTicker", "aliases", "identitySource"}


def require_collection_coverage(collected, requested, errors):
    """Publish usable securities regardless of the number of individual failures.

    A wholly unavailable region remains a systemic collection failure. Source
    membership, benchmark freshness and output schemas are validated separately.
    """
    if not collected:
        raise RuntimeError(f"Insufficient coverage: {collected}/{requested}; refusing publication")


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def restore_hk_sessions(symbol, payload, previous_rs, sessions):
    """Recover isolated traded HK sessions lost when an equity source changes.

    Never source today's bar here. A positive-volume observation from the
    exact published date is necessary, even on an exchange half-day.
    """
    source = payload.get("priceSource", {})
    if (not symbol.endswith(".HK") or source.get("provider") != "Yahoo Finance"
            or source.get("symbol") != symbol or len(sessions) < 3
            or not isinstance(previous_rs, dict) or not isinstance(previous_rs.get("histories"), dict)):
        return payload
    dates = previous_rs.get("historyDates", [])
    history = previous_rs["histories"].get(symbol)
    if (not isinstance(dates, list) or not dates or not all(isinstance(day, str) for day in dates)
            or dates != sorted(set(dates)) or dates[-1] != previous_rs.get("updatedAt")
            or dates[-1] > sessions[-1] or not isinstance(history, dict)):
        return payload
    fields = {"open": "open", "high": "high", "low": "low", "close": "price", "volume": "volume"}
    if any(not isinstance(history.get(k), list) or len(history[k]) != len(dates) for k in fields.values()):
        return payload
    records = {r["date"]: r for r in payload["records"]}
    if sessions[-1] not in records or len(records) != len(payload["records"]):
        return payload
    published = {day: i for i, day in enumerate(dates)}
    restored = []
    for j in range(1, len(sessions) - 1):
        day = sessions[j]
        if day in records or day not in published:
            continue
        i = published[day]
        bar = {key: history[field][i] for key, field in fields.items()}
        if (not all(_finite(v) and v > 0 for v in bar.values())
                or not bar["low"] <= bar["close"] <= bar["high"]
                or not bar["low"] <= bar["open"] <= bar["high"]):
            continue
        before, after = records.get(sessions[j - 1]), records.get(sessions[j + 1])
        # Require an independently traded anchor and the same price scale on
        # both sides. Do not cross a suspension, split or adjustment change.
        if (not before or not after or not i or dates[i - 1] != sessions[j - 1]
                or not all(_finite(r.get(k)) and r[k] > 0 for r in (before, after)
                           for k in ("close", "adjClose", "volume"))
                or round(before["close"], 4) != history["price"][i - 1]
                or before["volume"] != history["volume"][i - 1]):
            continue
        left = before["adjClose"] / before["close"]
        right = after["adjClose"] / after["close"]
        if not math.isclose(left, right, rel_tol=1e-6) or not math.isfinite(bar["close"] * right):
            continue
        restored.append({**bar, "date": day, "adjClose": bar["close"] * right})
    if not restored:
        return payload
    # Keep the provider cache separate so a later dividend or split always
    # uses the freshly fetched adjustment basis, including on a retry.
    return {**payload, "records": sorted([*payload["records"], *restored], key=lambda r: r["date"]),
            "priceSource": {**source, "restoredSessions": [r["date"] for r in restored],
                            "restoredBasis": "Published HKD OHLCV with matching adjacent adjustment factors"}}


def preserve_published_trend(output, previous):
    """Keep dated scores lost to rolling-window warm-up or the end of provisional scoring."""
    trend = output["trend"]
    prior = previous.get("trend", {})
    old_rs = previous.get("rs", {})
    if not isinstance(prior, dict) or not isinstance(old_rs, dict):
        return
    old_dates = prior.get("historyDates", [])
    old_price_dates = old_rs.get("historyDates", [])
    prior_histories = prior.get("histories")
    prior_prices = old_rs.get("histories")
    dates = trend["historyDates"]
    for axis in (old_dates, old_price_dates):
        if (not isinstance(axis, list) or not axis or not all(isinstance(d, str) for d in axis)
                or axis != sorted(set(axis))):
            return
    if (not isinstance(prior_histories, dict) or not isinstance(prior_histories.get("all"), dict)
            or not isinstance(prior_prices, dict)
            or old_dates[-1] != prior.get("updatedAt") or old_dates[-1] != old_price_dates[-1]
            or len(dates) < 2 or old_dates[-1] > dates[-1]):
        return
    # Use the higher precision RS chart close as well as the trend chart price.
    # Never carry a value to another date or fill a missing trading session.
    old_pos = {day: i for i, day in enumerate(old_dates)}
    old_price_pos = {day: i for i, day in enumerate(old_price_dates)}
    price_pos = {day: i for i, day in enumerate(output["rs"]["historyDates"])}
    overlap = [(j, old_pos[day], price_pos[day], old_price_pos[day])
               for j, day in enumerate(dates[:-1])
               if day in old_pos and day in old_price_pos and day in price_pos]
    for row in trend["rows"]["all"]:
        ticker = row["ticker"]
        if row.get("dataStatus") == "stale":
            continue
        history = trend["histories"]["all"][ticker]
        old = prior_histories["all"].get(ticker)
        if not isinstance(prior_prices.get(ticker), dict):
            continue
        old_prices = prior_prices[ticker].get("price")
        prices = output["rs"]["histories"][ticker]["price"]
        if (not isinstance(old_prices, list) or len(old_prices) != len(old_price_pos)
                or not isinstance(old, dict)
                or any(not isinstance(old.get(k), list) or len(old[k]) != len(old_dates)
                       for k in ("score", "rank", "price"))):
            continue
        for j, i, new_idx, old_idx in overlap:
            if history["score"][j] is not None or history["rank"][j] is not None:
                continue
            score, rank = old["score"][i], old["rank"][i]
            if not (_finite(score) and 0 <= score <= 10 and int(score) == score
                    and _finite(rank) and rank >= 1 and int(rank) == rank
                    and _finite(prices[new_idx]) and prices[new_idx] > 0
                    and prices[new_idx] == old_prices[old_idx]
                    and history["price"][j] == old["price"][i] == round(prices[new_idx], 2)):
                continue
            history["score"][j], history["rank"][j] = score, rank
            if (j == len(dates) - 2 and row["asOfDate"] == dates[-1]
                    and row["score"] is not None and row["rank"] is not None):
                row["scoreChange"] = int(row["score"] - score)
                row["rankChange"] = int(rank - row["rank"])


def _align_history(history, previous_dates, next_dates, required, as_of):
    if not isinstance(history, dict) or not required.issubset(history):
        raise ValueError("Incomplete previous history")
    if not previous_dates or len(previous_dates) != len(set(previous_dates)) or previous_dates != sorted(previous_dates):
        raise ValueError("Invalid previous history dates")
    for day in previous_dates:
        if date.fromisoformat(day).isoformat() != day:
            raise ValueError("Noncanonical previous history date")
    if as_of not in previous_dates:
        raise ValueError("Previous asOfDate is absent from history")
    last_index = previous_dates.index(as_of)
    result = {}
    for key, values in history.items():
        if not isinstance(values, list) or len(values) != len(previous_dates):
            raise ValueError("Previous history length mismatch")
        if any(value is not None and not _finite(value) for value in values):
            raise ValueError("Invalid previous history value")
        if any(value is not None for value in values[last_index + 1:]):
            raise ValueError("Previous observations exceed asOfDate")
        dated = dict(zip(previous_dates, values))
        result[key] = [dated.get(day) for day in next_dates]
    price = history["price"][last_index]
    if not _finite(price) or price <= 0:
        raise ValueError("Previous asOfDate has no valid price")
    if "volume" in required and (not _finite(history["volume"][last_index]) or history["volume"][last_index] <= 0):
        raise ValueError("Previous asOfDate has no real trading volume")
    return result


def _retained_pair(previous, member, output, error):
    symbol = member["ticker"]
    old_rs = previous.get("rs", {})
    old_trend = previous.get("trend", {})
    rs_matches = [row for row in old_rs.get("rows", []) if row.get("ticker") == symbol]
    trend_matches = [row for row in old_trend.get("rows", {}).get("all", []) if row.get("ticker") == symbol]
    if len(rs_matches) != 1 or len(trend_matches) != 1:
        raise ValueError("Previous RS/trend row pair is unavailable")
    old_row, old_trow = rs_matches[0], trend_matches[0]
    as_of = old_row.get("asOfDate")
    if not isinstance(as_of, str) or date.fromisoformat(as_of).isoformat() != as_of:
        raise ValueError("Previous asOfDate is invalid")
    if as_of != old_trow.get("asOfDate") or as_of > output["rs"]["updatedAt"]:
        raise ValueError("Previous row dates disagree or would roll backward")
    if any(not _finite(row.get("price")) or row["price"] <= 0 for row in (old_row, old_trow)):
        raise ValueError("Previous row has no valid price")
    history = _align_history(old_rs.get("histories", {}).get(symbol), old_rs.get("historyDates", []),
                             output["rs"]["historyDates"], RS_HISTORY_KEYS, as_of)
    thistory = _align_history(old_trend.get("histories", {}).get("all", {}).get(symbol),
                              old_trend.get("historyDates", []), output["trend"]["historyDates"],
                              TREND_HISTORY_KEYS, as_of)
    row, trow = deepcopy(old_row), deepcopy(old_trow)
    for field in MEMBER_FIELDS:
        row.pop(field, None)
        trow.pop(field, None)
    # Current membership, source aliases and watchlist flags are not stale price data.
    row.update(deepcopy(member))
    trow.update(deepcopy(member))
    if member.get("name") == symbol:
        row["name"] = old_row.get("name", symbol)
        trow["name"] = old_trow.get("name", symbol)
    for item in (row, trow):
        item["dataStatus"] = "stale"
        item["collectionError"] = error
    return row, history, trow, thistory


def retain_failed_securities(output, previous, members):
    """Merge only failed current members after all fresh scoring has completed.

    Missing first-time securities remain explicitly listed in ``meta.missing``.
    Repeated failures retain their original observation dates and never forward
    fill a chart, recompute a stale score, or resurrect removed constituents.
    """
    errors = output["meta"]["missing"]
    fresh = len(output["rs"]["rows"])
    current = {member["ticker"]: member for member in members}
    if not set(errors).issubset(current):
        raise ValueError("Collection failures contain inactive securities")
    if set(errors) & {row["ticker"] for row in output["rs"]["rows"]}:
        raise ValueError("Failed security was included in fresh scoring")
    retained, omitted, reused_current = [], [], {}
    for symbol, error in list(errors.items()):
        try:
            row, history, trow, thistory = _retained_pair(previous or {}, current[symbol], output, error)
        except (KeyError, TypeError, ValueError, AttributeError):
            omitted.append(symbol)
            continue
        prior_meta = (previous or {}).get("meta", {})
        prior_row = next((item for item in previous["rs"]["rows"] if item.get("ticker") == symbol), {})
        prior_trow = next((item for item in previous["trend"]["rows"]["all"] if item.get("ticker") == symbol), {})
        # A same-session retry must not turn an already published, fully verified
        # observation into stale data merely because a provider is down now.
        # Keep the exact dated price/score history and disclose the retry error.
        is_verified_current = (
            prior_meta.get("covered") == len(previous["rs"]["rows"])
            and symbol not in prior_meta.get("missing", {})
            and previous["rs"].get("updatedAt") == output["rs"]["updatedAt"]
            and row["asOfDate"] == trow["asOfDate"] == output["rs"]["updatedAt"]
            and not prior_row.get("dataStatus") and not prior_row.get("collectionError")
            and not prior_trow.get("dataStatus") and not prior_trow.get("collectionError")
            and history["price"][-1] == row["price"]
            and history["rsRatingAll"][-1] == row["rsRatingAll"]
            and thistory["price"][-1] == trow["price"]
            and thistory["score"][-1] == trow["score"]
        )
        if is_verified_current:
            for item in (row, trow):
                item.pop("dataStatus", None)
                item.pop("collectionError", None)
            errors.pop(symbol)
            reused_current[symbol] = error
        else:
            retained.append(symbol)
        output["rs"]["rows"].append(row)
        output["rs"]["histories"][symbol] = history
        output["trend"]["rows"]["all"].append(trow)
        output["trend"]["histories"]["all"][symbol] = thistory
    output["rs"]["rows"].sort(key=lambda row: (-(row.get("rsRatingAll") or 0), row["ticker"]))
    output["trend"]["rows"]["all"].sort(key=lambda row: (row.get("rank") is None, row.get("rank") or 9999, row["ticker"]))
    output["meta"].update(requested=len(members), covered=len(output["rs"]["rows"]),
                           fresh=len(output["rs"]["rows"]) - len(retained),
                           retained=sorted(retained), omitted=sorted(omitted))
    if reused_current:
        output["meta"]["reusedCurrent"] = reused_current
    return output
