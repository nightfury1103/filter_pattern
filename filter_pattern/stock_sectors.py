"""Equal-weight stock sector returns and close-based RRG trails."""
from __future__ import annotations

from collections import defaultdict
from math import isfinite


# Reuse the daily benchmark close histories already refreshed by Market Compass.
BENCHMARKS = {
    "US stock": ("US500", "S&P 500"),
    "Vietnam stock": ("E1VFVN30", "E1VFVN30 (VN30 proxy)"),
}
UNCLASSIFIED = "Unclassified"


def assign_stock_sectors(payload: dict, memberships: dict[str, dict[str, str]]) -> None:
    for bucket in ("candidates", "rejected", "near_matches", "review_setups", "trigger_warnings", "watchlist_dropped"):
        for row in payload.get(bucket, []):
            market = row.get("market")
            if market in BENCHMARKS:
                symbol = row["symbol"].upper().replace("-", ".").replace("/", ".")
                sector = memberships.get(market, {}).get(symbol)
                row["sector"] = sector or row.get("sector") or UNCLASSIFIED


def sector_return_totals(universe, downloaded: dict, payload: dict) -> dict:
    """Keep sums and counts so shard results can be merged without changing weights."""
    sectors = {
        (row["market"], row["symbol"]): row["sector"]
        for row in payload.get("candidates", []) + payload.get("rejected", [])
        if row.get("sector") and row["sector"] != UNCLASSIFIED
    }
    totals = {}
    for item in universe:
        benchmark = BENCHMARKS.get(item.market)
        if benchmark is None or item.symbol.upper() == benchmark[0]:
            continue
        sector = sectors.get((item.market, item.symbol))
        candles = downloaded.get(item.yahoo_symbol)
        if not sector or not isinstance(candles, list):
            continue
        sessions = totals.setdefault(item.market, {}).setdefault(sector, {})
        closes = {
            candle.datetime.date().isoformat(): candle.close
            for candle in candles if isfinite(candle.close) and candle.close > 0
        }
        dates = sorted(closes)
        for previous, current in zip(dates, dates[1:]):
            key = f"{previous}/{current}"
            change = closes[current] / closes[previous] - 1
            if isfinite(change):
                pair = sessions.setdefault(key, [0.0, 0])
                pair[0] += change
                pair[1] += 1
    return totals


def daily_closes(history: object) -> dict[str, float]:
    closes = {}
    if not isinstance(history, list):
        return closes
    for bar in history:
        if not isinstance(bar, dict):
            continue
        date, value = bar.get("date"), bar.get("close")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        try:
            close = float(value)
        except OverflowError:
            continue
        if isinstance(date, str) and date and isfinite(close) and close > 0:
            closes[date] = close
    return closes


def close_rrg_point(date: str, relative: list[float], ratios: list[float]) -> dict | None:
    if len(relative) < 10:
        return None
    ratio = 100 * relative[-1] / (sum(relative[-10:]) / 10)
    ratios.append(ratio)
    if len(ratios) < 5:
        return None
    momentum = 100 * ratio / (sum(ratios[-5:]) / 5)
    return {"date": date, "x": ratio, "y": momentum}


def sector_rrg(total_batches: list[dict], compass: dict) -> dict:
    from .rrg_dashboard import rrg_quadrant

    if not isinstance(compass, dict):
        return {}
    assets = compass.get("assets")
    if not isinstance(assets, dict):
        return {}

    charts = {}
    for market, (ticker, label) in BENCHMARKS.items():
        batches = [
            batch[market]
            for batch in total_batches
            if isinstance(batch, dict) and isinstance(batch.get(market), dict)
        ]
        if not batches:
            continue
        asset = assets.get(ticker)
        history = (asset.get("close_history") or asset.get("history")) if isinstance(asset, dict) else None
        closes = daily_closes(history)
        dates = sorted(closes)
        if len(dates) < 2:
            continue
        sectors = defaultdict(list)
        for batch in batches:
            for sector, sessions in batch.items():
                if sector not in (ticker, label, UNCLASSIFIED) and isinstance(sessions, dict):
                    sectors[sector].append(sessions)
        rows = []
        for sector, sessions in sorted(sectors.items()):
            relative = [1.0]
            ratios = []
            points = []
            latest_count = 0
            for previous, current in zip(dates, dates[1:]):
                key = f"{previous}/{current}"
                pairs = [
                    shard[key]
                    for shard in sessions
                    if key in shard and isinstance(shard[key], (list, tuple)) and len(shard[key]) >= 2
                ]
                if not pairs:
                    # Restart at a gap, so rolling windows use consecutive benchmark sessions.
                    relative = [1.0]
                    ratios.clear()
                    continue
                total_return = sum(pair[0] for pair in pairs)
                total_count = sum(pair[1] for pair in pairs)
                if not isfinite(total_return) or not isfinite(total_count) or total_count <= 0:
                    relative = [1.0]
                    ratios.clear()
                    continue
                latest_count = int(total_count)
                average_return = total_return / total_count
                next_relative = relative[-1] * (1 + average_return) / (closes[current] / closes[previous])
                if not isfinite(next_relative) or next_relative <= 0:
                    relative = [1.0]
                    ratios.clear()
                    continue
                relative.append(next_relative)
                if point := close_rrg_point(current, relative, ratios):
                    points.append(point)
            if points:
                latest = points[-1]
                rows.append({
                    "sector": sector,
                    "quadrant": rrg_quadrant(latest["x"], latest["y"]),
                    "series": points[-5:],
                    "stock_count": latest_count,
                })
        if rows:
            charts[market] = {"benchmark": label, "sectors": rows}
    return charts
