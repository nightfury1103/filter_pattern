from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from math import isfinite, isnan

import requests

from .models import Candle


SUPPORTED_TIMEFRAMES = {"D1", "H4"}


def load_yahoo_ohlcv(symbol: str, period: str = "2y", timeframe: str = "D1") -> list[Candle]:
    try:
        import yfinance as yf
    except ImportError as exc:
        raise RuntimeError("yfinance is required for market scans. Run: python -m pip install -e '.[dev]'") from exc

    active_timeframe = _normalize_timeframe(timeframe)
    frame = yf.download(
        symbol,
        period=period,
        interval=_yahoo_interval(active_timeframe),
        auto_adjust=False,
        progress=False,
        threads=False,
    )
    candles = _candles_from_frame(frame, symbol, active_timeframe)
    if active_timeframe == "H4":
        return _resample_to_h4(candles)
    return candles


def load_yahoo_ohlcv_many(
    symbols: list[str],
    period: str = "2y",
    timeframe: str = "D1",
) -> dict[str, list[Candle] | Exception]:
    active_timeframe = _normalize_timeframe(timeframe)
    unique_symbols = list(dict.fromkeys(symbols))
    if not unique_symbols:
        return {}
    if len(unique_symbols) == 1:
        symbol = unique_symbols[0]
        try:
            return {symbol: load_yahoo_ohlcv(symbol, period, active_timeframe)}
        except Exception as exc:  # noqa: BLE001 - returned per symbol for scanner reporting.
            return {symbol: exc}

    try:
        import yfinance as yf
    except ImportError as exc:
        return {symbol: RuntimeError("yfinance is required for market scans. Run: python -m pip install -e '.[dev]'") for symbol in unique_symbols}

    frame = yf.download(
        unique_symbols,
        period=period,
        interval=_yahoo_interval(active_timeframe),
        auto_adjust=False,
        group_by="ticker",
        progress=False,
        threads=True,
    )
    results: dict[str, list[Candle] | Exception] = {}
    for symbol in unique_symbols:
        try:
            if frame.empty:
                raise ValueError(f"No Yahoo Finance {active_timeframe} data returned for {symbol}")
            if not (hasattr(frame.columns, "nlevels") and frame.columns.nlevels > 1):
                raise ValueError(f"Yahoo Finance batch data missing ticker level for {symbol}")
            available = set(frame.columns.get_level_values(0))
            if symbol not in available:
                raise ValueError(f"No Yahoo Finance {active_timeframe} data returned for {symbol}")
            candles = _candles_from_frame(frame[symbol], symbol, active_timeframe)
            results[symbol] = _resample_to_h4(candles) if active_timeframe == "H4" else candles
        except Exception as exc:  # noqa: BLE001 - returned per symbol for scanner reporting.
            results[symbol] = exc
    return results


def load_ccxt_ohlcv_many(
    symbols: list[str],
    period: str = "2y",
    timeframe: str = "D1",
    exchange_id: str = "binance,bybit,okx,mexc",
    market_type: str = "spot",
) -> dict[str, list[Candle] | Exception]:
    active_timeframe = _normalize_timeframe(timeframe)
    unique_symbols = list(dict.fromkeys(symbols))
    if not unique_symbols:
        return {}

    try:
        import ccxt
    except ImportError as exc:
        return {
            symbol: RuntimeError("ccxt is required for crypto market scans. Run: python -m pip install -e '.[dev]'")
            for symbol in unique_symbols
        }

    results: dict[str, list[Candle] | Exception] = {}
    unresolved = set(unique_symbols)
    exchange_errors: list[str] = []
    ccxt_timeframe = _ccxt_timeframe(active_timeframe)
    limit = _ccxt_limit(period, active_timeframe)

    for active_exchange_id in _exchange_ids(exchange_id):
        if not unresolved:
            break
        exchange_class = getattr(ccxt, active_exchange_id, None)
        if exchange_class is None:
            exchange_errors.append(f"Unknown CCXT exchange: {active_exchange_id}")
            continue

        exchange = exchange_class({"enableRateLimit": True})
        try:
            exchange.load_markets()
        except Exception as exc:  # noqa: BLE001 - keep fallback exchanges available.
            exchange_errors.append(f"{active_exchange_id}: {exc}")
            close = getattr(exchange, "close", None)
            if callable(close):
                close()
            continue

        exchange_symbols = []
        for raw_symbol in list(unresolved):
            ccxt_symbol = _first_available_ccxt_symbol(raw_symbol, market_type, exchange.markets)
            if ccxt_symbol is not None:
                exchange_symbols.append((raw_symbol, ccxt_symbol))
            else:
                candidates = ", ".join(_ccxt_symbol_candidates(raw_symbol, market_type))
                results[raw_symbol] = ValueError(f"{candidates} is not available on CCXT exchange {active_exchange_id}")

        workers = _ccxt_worker_count(len(exchange_symbols))
        if exchange_symbols:
            print(f"CCXT fetch: exchange={active_exchange_id} symbols={len(exchange_symbols)} workers={workers}")
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {
                executor.submit(_fetch_ccxt_ohlcv, exchange, raw_symbol, ccxt_symbol, active_timeframe, ccxt_timeframe, limit): raw_symbol
                for raw_symbol, ccxt_symbol in exchange_symbols
            }
            for future in as_completed(futures):
                raw_symbol = futures[future]
                try:
                    results[raw_symbol] = future.result()
                    unresolved.remove(raw_symbol)
                except Exception as exc:  # noqa: BLE001 - returned per symbol for scanner reporting.
                    results[raw_symbol] = exc
        close = getattr(exchange, "close", None)
        if callable(close):
            close()

    for raw_symbol in unresolved:
        last_error = results.get(raw_symbol)
        detail = str(last_error) if isinstance(last_error, Exception) else "; ".join(exchange_errors)
        results[raw_symbol] = ValueError(f"No CCXT {active_timeframe} data returned for {raw_symbol}. {detail}")
    return results


def _fetch_ccxt_ohlcv(exchange, raw_symbol: str, ccxt_symbol: str, active_timeframe: str, ccxt_timeframe: str, limit: int) -> list[Candle]:
    rows = exchange.fetch_ohlcv(ccxt_symbol, timeframe=ccxt_timeframe, limit=limit)
    if not rows:
        raise ValueError(f"No CCXT {active_timeframe} data returned for {raw_symbol}")
    candles = [candle for row in rows if (candle := _ccxt_candle(row)) is not None]
    if not candles:
        raise ValueError(f"No usable CCXT {active_timeframe} candles for {raw_symbol}")
    return candles


def load_vnstock_ohlcv_many(
    symbols: list[str],
    period: str = "2y",
    timeframe: str = "D1",
    source: str | None = None,
    requests_per_minute: int | None = None,
) -> dict[str, list[Candle] | Exception]:
    active_timeframe = _normalize_timeframe(timeframe)
    unique_symbols = list(dict.fromkeys(symbols))
    if not unique_symbols:
        return {}

    active_source = (source or os.environ.get("VNSTOCK_SOURCE") or "AUTO").strip().upper()
    rpm = _vnstock_requests_per_minute(requests_per_minute)
    delay_seconds = 60.0 / rpm if rpm > 0 else 0.0
    results: dict[str, list[Candle] | Exception] = {}
    last_request_at: float | None = None

    for symbol in unique_symbols:
        if last_request_at is not None and delay_seconds > 0:
            elapsed = time.monotonic() - last_request_at
            if elapsed < delay_seconds:
                time.sleep(delay_seconds - elapsed)
        last_request_at = time.monotonic()
        try:
            results[symbol] = _load_vietnam_ohlcv(symbol, period, active_timeframe, active_source)
        except KeyboardInterrupt:
            raise
        except Exception as exc:  # noqa: BLE001 - returned per symbol for scanner reporting.
            results[symbol] = RuntimeError(f"VNStock {active_source} {active_timeframe} data failed for {symbol}: {exc}")
    return results


_VIETNAM_TIMEZONE = timezone(timedelta(hours=7))


def _load_vietnam_ohlcv(symbol: str, period: str, timeframe: str, source: str) -> list[Candle]:
    start, end = _period_date_range(period)
    start_dt = datetime.fromisoformat(start).replace(tzinfo=_VIETNAM_TIMEZONE)
    now = int(datetime.now(timezone.utc).timestamp())
    days = (date.fromisoformat(end) - start_dt.date()).days + 1
    timeout = _vnstock_request_timeout_seconds() or 15
    sources = [source] if source in {"DNSE", "VCI"} else ["VCI", "DNSE"]
    errors = []
    for provider in sources:
        try:
            if provider == "DNSE":
                response = requests.get(
                    "https://services.entrade.com.vn/chart-api/v2/ohlcs/stock",
                    params={"from": int(start_dt.timestamp()), "to": now, "symbol": symbol,
                            "resolution": "1H" if timeframe == "H4" else "1D"},
                    timeout=timeout,
                )
            else:
                response = requests.post(
                    "https://trading.vietcap.com.vn/api/chart/OHLCChart/gap-chart",
                    json={"timeFrame": "ONE_HOUR" if timeframe == "H4" else "ONE_DAY",
                          "symbols": [symbol], "to": now,
                          "countBack": min(5000, max(1, days * 24 + 24)) if timeframe == "H4" else max(1, days + 10)},
                    headers={"Content-Type": "application/json", "Accept": "application/json",
                             "User-Agent": "Mozilla/5.0", "Origin": "https://trading.vietcap.com.vn",
                             "Referer": "https://trading.vietcap.com.vn/"},
                    timeout=timeout,
                )
            if not 200 <= response.status_code < 300:
                raise ValueError(f"HTTP {response.status_code}: {response.text[:200]}")
            payload = response.json()
            if provider == "VCI":
                if not isinstance(payload, list) or len(payload) != 1:
                    raise ValueError("Vietcap payload must contain one symbol object")
                payload = payload[0]
            candles = _candles_from_chart_payload(payload, timeframe, 1000 if provider == "VCI" else 1)
            candles = [c for c in candles if c.datetime >= start_dt.replace(tzinfo=None)]
            if timeframe == "H4":
                candles = _resample_to_h4(candles)
            if not candles:
                raise ValueError(f"No usable {timeframe} candles for {symbol}")
            return candles
        except Exception as exc:  # noqa: BLE001 - try the backup on HTTP, payload, or empty-data failures.
            errors.append(f"{provider}: {exc}")
    raise ValueError("; ".join(errors))


def _candles_from_chart_payload(payload, timeframe: str, price_divisor: float) -> list[Candle]:
    fields = ("t", "o", "h", "l", "c", "v")
    if not isinstance(payload, dict) or any(not isinstance(payload.get(key), list) for key in fields):
        raise ValueError("Chart payload requires arrays t, o, h, l, c, v")
    if len({len(payload[key]) for key in fields}) != 1:
        raise ValueError("Chart payload arrays t, o, h, l, c, v must have equal length")

    candles: dict[datetime, Candle] = {}
    for timestamp, *values in zip(*(payload[key] for key in fields)):
        try:
            o, h, l, c = (float(value) / price_divisor for value in values[:4])
            if not _valid_prices(o, h, l, c):
                continue
            dt = datetime.fromtimestamp(float(timestamp), tz=_VIETNAM_TIMEZONE).replace(tzinfo=None)
        except (TypeError, ValueError, OverflowError, OSError):
            continue
        if timeframe == "D1":
            dt = dt.replace(hour=0, minute=0, second=0, microsecond=0)
        try:
            volume = float(values[4])
            if not isfinite(volume):
                volume = 0.0
        except (TypeError, ValueError):
            volume = 0.0
        candles[dt] = Candle(datetime=dt, open=o, high=h, low=l, close=c, volume=volume)
    return [candles[dt] for dt in sorted(candles)]


def _candles_from_frame(frame, symbol: str, timeframe: str) -> list[Candle]:
    if frame.empty:
        raise ValueError(f"No Yahoo Finance {timeframe} data returned for {symbol}")

    if hasattr(frame.columns, "nlevels") and frame.columns.nlevels > 1:
        frame.columns = frame.columns.get_level_values(0)

    candles: list[Candle] = []
    for timestamp, row in frame.iterrows():
        open_value = _row_value(row, "Open")
        high = _row_value(row, "High")
        low = _row_value(row, "Low")
        close = _row_value(row, "Close")
        volume = _row_value(row, "Volume", default=0.0)
        if not _valid_prices(open_value, high, low, close):
            continue
        dt = timestamp.to_pydatetime() if hasattr(timestamp, "to_pydatetime") else datetime.fromisoformat(str(timestamp))
        candles.append(
            Candle(
                datetime=dt.replace(tzinfo=None),
                open=float(open_value),
                high=float(high),
                low=float(low),
                close=float(close),
                volume=0.0 if _is_nan(volume) else float(volume),
            )
        )

    if not candles:
        raise ValueError(f"No usable Yahoo Finance {timeframe} candles for {symbol}")
    return candles


def _normalize_timeframe(timeframe: str) -> str:
    normalized = timeframe.upper()
    if normalized not in SUPPORTED_TIMEFRAMES:
        raise ValueError("supported timeframes are D1 and H4")
    return normalized


def _yahoo_interval(timeframe: str) -> str:
    if timeframe == "H4":
        return "1h"
    return "1d"


def _resample_to_h4(candles: list[Candle]) -> list[Candle]:
    grouped: dict[datetime, list[Candle]] = {}
    for candle in candles:
        bucket_hour = (candle.datetime.hour // 4) * 4
        bucket = candle.datetime.replace(hour=bucket_hour, minute=0, second=0, microsecond=0)
        grouped.setdefault(bucket, []).append(candle)

    h4_candles: list[Candle] = []
    for bucket in sorted(grouped):
        items = sorted(grouped[bucket], key=lambda item: item.datetime)
        h4_candles.append(
            Candle(
                datetime=bucket,
                open=items[0].open,
                high=max(item.high for item in items),
                low=min(item.low for item in items),
                close=items[-1].close,
                volume=sum(item.volume for item in items),
            )
        )
    return h4_candles


def _ccxt_timeframe(timeframe: str) -> str:
    if timeframe == "H4":
        return "4h"
    return "1d"


def _ccxt_limit(period: str, timeframe: str) -> int:
    days = _period_to_days(period)
    if timeframe == "H4":
        return max(120, min(1000, days * 6))
    return max(120, min(1000, days))


def _period_to_days(period: str) -> int:
    cleaned = period.strip().lower()
    if not cleaned:
        return 730
    if cleaned.endswith("mo"):
        try:
            return int(cleaned[:-2]) * 30
        except ValueError:
            return 730
    try:
        value = int(cleaned[:-1])
    except ValueError:
        return 730
    unit = cleaned[-1]
    if unit == "d":
        return value
    if unit == "y":
        return value * 365
    return 730


def _period_date_range(period: str) -> tuple[str, str]:
    days = _period_to_days(period)
    end = date.today()
    start = end - timedelta(days=days)
    return start.isoformat(), end.isoformat()


def _vnstock_requests_per_minute(requests_per_minute: int | None = None) -> int:
    if requests_per_minute is not None:
        return max(1, requests_per_minute)
    raw = os.environ.get("VNSTOCK_REQUESTS_PER_MINUTE", "18")
    try:
        return max(1, int(raw))
    except ValueError:
        return 18


def _vnstock_request_timeout_seconds() -> int:
    raw = os.environ.get("VNSTOCK_REQUEST_TIMEOUT_SECONDS", "20")
    try:
        return max(0, int(raw))
    except ValueError:
        return 20


def _ccxt_symbol(symbol: str, market_type: str = "spot") -> str:
    return _ccxt_symbol_candidates(symbol, market_type)[0]


def _ccxt_symbol_candidates(symbol: str, market_type: str = "spot") -> list[str]:
    normalized = symbol.upper().replace("-", "").replace("/", "")
    suffix = ":USDT" if _normalize_crypto_market_type(market_type) == "perp" else ""
    if normalized.endswith("USDT"):
        base = normalized[:-4]
        candidates = [f"{base}/USDT{suffix}"]
        if suffix and base.isalpha() and 1 <= len(base) <= 5:
            candidates.append(f"{base}STOCK/USDT{suffix}")
        return candidates
    if normalized.endswith("USD"):
        base = normalized[:-3]
        candidates = [f"{base}/USDT{suffix}"]
        if suffix and base.isalpha() and 1 <= len(base) <= 5:
            candidates.append(f"{base}STOCK/USDT{suffix}")
        return candidates
    return [symbol]


def _first_available_ccxt_symbol(symbol: str, market_type: str, markets: dict) -> str | None:
    for candidate in _ccxt_symbol_candidates(symbol, market_type):
        if candidate in markets:
            return candidate
    return None


def _ccxt_worker_count(symbol_count: int) -> int:
    if symbol_count <= 0:
        return 1
    raw = os.environ.get("CCXT_MAX_WORKERS", "8")
    try:
        requested = int(raw)
    except ValueError:
        requested = 8
    return max(1, min(symbol_count, requested, 24))


def _normalize_crypto_market_type(market_type: str) -> str:
    normalized = str(market_type or "").strip().lower()
    if normalized in {"perp", "perpetual", "future", "futures", "swap"}:
        return "perp"
    return "spot"


def _exchange_ids(exchange_id: str) -> list[str]:
    ids = [item.strip() for item in exchange_id.split(",") if item.strip()]
    return ids or ["binance"]


def _ccxt_candle(row: list[float]) -> Candle | None:
    timestamp_ms, *prices, volume = row[:6]
    open_value, high, low, close = map(float, prices)
    if not _valid_prices(open_value, high, low, close):
        return None
    return Candle(
        datetime=datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc).replace(tzinfo=None),
        open=open_value,
        high=high,
        low=low,
        close=close,
        volume=float(volume),
    )


def _valid_prices(*prices: float) -> bool:
    return all(isfinite(price) and price > 0 for price in prices)


def _row_value(row, name: str, default: float | None = None) -> float:
    if name not in row:
        if default is None:
            raise ValueError(f"Yahoo Finance data missing {name}")
        return default
    value = row[name]
    return float(value)


def _is_nan(value: float) -> bool:
    try:
        return isnan(value)
    except TypeError:
        return False
