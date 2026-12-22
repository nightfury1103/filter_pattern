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


def assign_stock_sectors(
    payload: dict, memberships: dict[str, dict[str, str]], catalogue_sectors: dict[str, str] | None = None,
) -> None:
    for bucket in ("candidates", "rejected", "near_matches", "review_setups", "trigger_warnings", "watchlist_dropped"):
        for row in payload.get(bucket, []):
            market = row.get("market")
            if market in BENCHMARKS:
                symbol = row["symbol"].upper().replace("-", ".").replace("/", ".")
                sector = memberships.get(market, {}).get(symbol)
                index_sector = sector or row.get("sector_index_sector", row.get("sector")) or UNCLASSIFIED
                fallback = (catalogue_sectors or {}).get(symbol) if market == "US stock" else None
                row["sector"] = sector or fallback or index_sector
                if row["sector"] != index_sector:
                    # Catalogue classification is for cards and individual stock RRG.
                    row["sector_index_sector"] = index_sector
                else:
                    row.pop("sector_index_sector", None)


def sector_return_totals(universe, downloaded: dict, payload: dict) -> dict:
    """Keep sums and counts so shard results can be merged without changing weights."""
    sectors = {
        (row["market"], row["symbol"]): row.get("sector_index_sector", row.get("sector"))
        for row in payload.get("candidates", []) + payload.get("rejected", [])
        if row.get("sector_index_sector", row.get("sector"))
        and row.get("sector_index_sector", row.get("sector")) != UNCLASSIFIED
    }
    totals = {}
    for item in universe:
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


def _positive_close(value) -> float | None:
    """Return finite positive float close, rejecting booleans and non-numeric values."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    numeric = float(value)
    return numeric if isfinite(numeric) and numeric > 0 else None


def benchmark_closes(compass: dict, ticker: str) -> dict[str, float]:
    assets = compass.get("assets") if isinstance(compass, dict) else None
    asset = assets.get(ticker) if isinstance(assets, dict) else None
    if not isinstance(asset, dict):
        return {}
    for key in ("history", "benchmark_closes"):
        history = asset.get(key)
        if not isinstance(history, list):
            continue
        closes = {}
        for bar in history:
            if not isinstance(bar, dict):
                continue
            date = bar.get("date")
            close = _positive_close(bar.get("close"))
            if isinstance(date, str) and date and close is not None:
                closes[date] = close
        if len(closes) >= 2:
            return closes
    return {}


def sector_rrg(total_batches: list[dict], compass: dict) -> dict:
    from .rrg_dashboard import rrg_quadrant

    charts = {}
    for market, (ticker, label) in BENCHMARKS.items():
        batches = [
            batch[market]
            for batch in total_batches
            if isinstance(batch, dict) and isinstance(batch.get(market), dict)
        ]
        if not batches:
            continue
        closes = benchmark_closes(compass, ticker)
        dates = sorted(closes)
        if len(dates) < 2:
            continue
        sectors = defaultdict(list)
        for batch in batches:
            for sector, sessions in batch.items():
                if isinstance(sessions, dict):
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
                if len(relative) >= 10:
                    ratio = 100 * relative[-1] / (sum(relative[-10:]) / 10)
                    ratios.append(ratio)
                    if len(ratios) >= 5:
                        momentum = 100 * ratio / (sum(ratios[-5:]) / 5)
                        points.append({"date": current, "x": ratio, "y": momentum})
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
