from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import json
from pathlib import Path
import io
import csv
import zipfile
from typing import Literal
from urllib.parse import urlencode
from urllib.request import urlopen
from urllib.error import HTTPError, URLError

import pyarrow as pa
import pyarrow.parquet as pq

from .engine import GridConfig, GridTrader

Precision = Literal["coarse", "medium", "high"]

FAPI_BASE_URL = "https://fapi.binance.com"
VISION_BASE_URL = "https://data.binance.vision/data/futures/um/daily/aggTrades"
DAY_MS = 24 * 60 * 60 * 1000
VALID_PRECISIONS = {"coarse", "medium", "high"}


def parse_time_to_ms(value: str | int | float) -> int:
    if isinstance(value, (int, float)):
        return int(value)

    text = value.strip()
    if text.isdigit():
        return int(text)

    if text.endswith("Z"):
        text = text[:-1] + "+00:00"

    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


def _http_get_json(path: str, params: dict) -> list:
    query = urlencode(params)
    url = f"{FAPI_BASE_URL}{path}?{query}"
    with urlopen(url, timeout=20) as response:
        body = response.read().decode("utf-8")
    return json.loads(body)


def _default_cache_dir() -> Path:
    return Path("data") / "binance_futures"


def _day_start_ms(ts_ms: int) -> int:
    return (ts_ms // DAY_MS) * DAY_MS


def _day_file_path(cache_dir: Path, symbol: str, precision: Precision, day_start_ms: int) -> Path:
    day = datetime.fromtimestamp(day_start_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
    return cache_dir / symbol / precision / f"{day}.parquet"


def _day_meta_path(day_file_path: Path) -> Path:
    return day_file_path.with_suffix(".meta.json")


def _day_text_from_ms(day_start_ms: int) -> str:
    return datetime.fromtimestamp(day_start_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def _parse_day_to_start_ms(day: str) -> int:
    parsed = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


def _download_url_bytes(url: str) -> bytes | None:
    try:
        with urlopen(url, timeout=30) as response:
            return response.read()
    except (HTTPError, URLError):
        return None


def _load_vision_agg_trades_day(symbol: str, day_start_ms: int) -> list[tuple[int, float]]:
    day_text = _day_text_from_ms(day_start_ms)
    zip_name = f"{symbol}-aggTrades-{day_text}.zip"
    url = f"{VISION_BASE_URL}/{symbol}/{zip_name}"
    payload = _download_url_bytes(url)
    if not payload:
        return []

    result: list[tuple[int, float]] = []
    with zipfile.ZipFile(io.BytesIO(payload), "r") as archive:
        csv_names = [name for name in archive.namelist() if name.endswith(".csv")]
        if not csv_names:
            return []
        with archive.open(csv_names[0], "r") as csv_file:
            text_stream = io.TextIOWrapper(csv_file, encoding="utf-8")
            reader = csv.reader(text_stream)
            for row in reader:
                if not row or row[0] == "agg_trade_id":
                    continue
                if len(row) < 6:
                    continue
                try:
                    price = float(row[1])
                    ts = int(row[5])
                except ValueError:
                    continue
                result.append((ts, price))
    result.sort(key=lambda item: item[0])
    return result


def _project_vision_points_for_precision(points: list[tuple[int, float]], precision: Precision) -> list[tuple[int, float]]:
    if precision == "high":
        return points
    if precision == "medium":
        return to_medium_precision(points)
    return []


def _normalize_intervals(intervals: list[list[int]]) -> list[list[int]]:
    if not intervals:
        return []
    sorted_intervals = sorted(intervals, key=lambda item: item[0])
    merged: list[list[int]] = [sorted_intervals[0][:]]
    for start, end in sorted_intervals[1:]:
        if start <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def _missing_intervals(target_start: int, target_end: int, covered: list[list[int]]) -> list[tuple[int, int]]:
    missing: list[tuple[int, int]] = []
    cursor = target_start
    for start, end in _normalize_intervals(covered):
        if end < cursor:
            continue
        if start > target_end:
            break
        if start > cursor:
            missing.append((cursor, min(target_end, start - 1)))
        cursor = max(cursor, end + 1)
        if cursor > target_end:
            break
    if cursor <= target_end:
        missing.append((cursor, target_end))
    return missing


def _empty_day_payload(symbol: str, precision: Precision, day_start_ms: int) -> dict:
    return {
        "symbol": symbol,
        "precision": precision,
        "day_start_ms": day_start_ms,
        "intervals": [],
        "points": [],
    }


def _read_parquet_points(path: Path) -> list[list[float | int]]:
    if not path.exists():
        return []
    table = pq.read_table(path)
    columns = table.to_pydict()
    ts_list = columns.get("ts", [])
    price_list = columns.get("price", [])
    return [[int(ts), float(price)] for ts, price in zip(ts_list, price_list)]


def _write_parquet_points(path: Path, points: list[list[float | int]]) -> None:
    if not points:
        ts_values: list[int] = []
        price_values: list[float] = []
    else:
        ts_values = [int(item[0]) for item in points]
        price_values = [float(item[1]) for item in points]
    table = pa.table({"ts": ts_values, "price": price_values})
    pq.write_table(table, path)


def _load_day_cache(path: Path, symbol: str, precision: Precision, day_start_ms: int) -> dict:
    meta_path = _day_meta_path(path)
    legacy_json_path = path.with_suffix(".json")

    if meta_path.exists() or path.exists():
        payload = _empty_day_payload(symbol, precision, day_start_ms)
        if meta_path.exists():
            with meta_path.open("r", encoding="utf-8") as file:
                metadata = json.load(file)
            payload.update(
                {
                    "symbol": metadata.get("symbol", symbol),
                    "precision": metadata.get("precision", precision),
                    "day_start_ms": int(metadata.get("day_start_ms", day_start_ms)),
                    "intervals": metadata.get("intervals", []),
                }
            )
        payload["points"] = _read_parquet_points(path)
        return payload

    if legacy_json_path.exists():
        with legacy_json_path.open("r", encoding="utf-8") as file:
            old_payload = json.load(file)
        migrated = {
            "symbol": old_payload.get("symbol", symbol),
            "precision": old_payload.get("precision", precision),
            "day_start_ms": int(old_payload.get("day_start_ms", day_start_ms)),
            "intervals": old_payload.get("intervals", []),
            "points": old_payload.get("points", []),
        }
        _save_day_cache(path, migrated)
        return migrated

    return _empty_day_payload(symbol, precision, day_start_ms)


def _save_day_cache(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload["intervals"] = _normalize_intervals(payload.get("intervals", []))
    payload["points"] = sorted(payload.get("points", []), key=lambda item: item[0])
    _write_parquet_points(path, payload["points"])
    meta_path = _day_meta_path(path)
    metadata = {
        "symbol": payload.get("symbol"),
        "precision": payload.get("precision"),
        "day_start_ms": int(payload.get("day_start_ms", 0)),
        "intervals": payload.get("intervals", []),
        "point_count": len(payload.get("points", [])),
    }
    with meta_path.open("w", encoding="utf-8") as file:
        json.dump(metadata, file)


def _fetch_points_by_precision(
    *,
    symbol: str,
    precision: Precision,
    start_ms: int,
    end_ms: int,
) -> list[tuple[int, float]]:
    if precision == "coarse":
        return fetch_futures_klines(
            symbol=symbol,
            interval="1m",
            start_ms=start_ms,
            end_ms=end_ms,
        )
    agg = fetch_futures_agg_trades(symbol=symbol, start_ms=start_ms, end_ms=end_ms)
    if precision == "high":
        return agg
    if precision == "medium":
        return to_medium_precision(agg)
    raise ValueError("precision 必须是 coarse/medium/high")


def list_cache_coverage(
    *,
    cache_dir: str | None = None,
    symbol: str | None = None,
    precision: Precision | str | None = None,
    day: str | None = None,
) -> dict:
    base = Path(cache_dir) if cache_dir else _default_cache_dir()
    if precision is not None and precision not in VALID_PRECISIONS:
        raise ValueError("precision 必须是 coarse/medium/high")

    symbols = [symbol.upper()] if symbol else []
    if not symbols:
        if base.exists():
            symbols = sorted([p.name for p in base.iterdir() if p.is_dir()])
        else:
            symbols = []

    items: list[dict] = []
    for sym in symbols:
        symbol_dir = base / sym
        if not symbol_dir.exists():
            continue
        precisions = [precision] if precision else sorted([p.name for p in symbol_dir.iterdir() if p.is_dir()])
        for prec in precisions:
            if prec not in VALID_PRECISIONS:
                continue
            prec_dir = symbol_dir / prec
            if not prec_dir.exists():
                continue
            patterns = [f"{day}.meta.json"] if day else ["*.meta.json"]
            meta_files: list[Path] = []
            for pattern in patterns:
                meta_files.extend(sorted(prec_dir.glob(pattern)))

            for meta_file in meta_files:
                try:
                    metadata = json.loads(meta_file.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    metadata = {}
                parquet_file = meta_file.with_suffix(".parquet")
                day_start_ms = int(metadata.get("day_start_ms", 0))
                day_text = datetime.fromtimestamp(day_start_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d") if day_start_ms else meta_file.stem.replace(".meta", "")
                items.append(
                    {
                        "symbol": sym,
                        "precision": prec,
                        "day": day_text,
                        "day_start_ms": day_start_ms,
                        "intervals": metadata.get("intervals", []),
                        "point_count": int(metadata.get("point_count", 0)),
                        "parquet_exists": parquet_file.exists(),
                        "meta_file": str(meta_file),
                        "parquet_file": str(parquet_file),
                    }
                )

    return {
        "cache_dir": str(base),
        "count": len(items),
        "items": items,
    }


def clear_cache_day(
    *,
    symbol: str,
    precision: Precision | str,
    day: str,
    cache_dir: str | None = None,
) -> dict:
    sym = symbol.upper().strip()
    if precision not in VALID_PRECISIONS:
        raise ValueError("precision 必须是 coarse/medium/high")
    day_start_ms = _parse_day_to_start_ms(day)

    base = Path(cache_dir) if cache_dir else _default_cache_dir()
    parquet_path = _day_file_path(base, sym, precision, day_start_ms)
    meta_path = _day_meta_path(parquet_path)
    legacy_json_path = parquet_path.with_suffix(".json")

    removed_files: list[str] = []
    for path in [parquet_path, meta_path, legacy_json_path]:
        if path.exists():
            path.unlink()
            removed_files.append(str(path))

    return {
        "symbol": sym,
        "precision": precision,
        "day": day,
        "removed": len(removed_files) > 0,
        "removed_files": removed_files,
    }


def fetch_futures_klines(
    *,
    symbol: str,
    interval: str,
    start_ms: int,
    end_ms: int,
) -> list[tuple[int, float]]:
    if end_ms <= start_ms:
        raise ValueError("end_time 必须大于 start_time")

    cursor = start_ms
    results: list[tuple[int, float]] = []

    while cursor < end_ms:
        data = _http_get_json(
            "/fapi/v1/klines",
            {
                "symbol": symbol,
                "interval": interval,
                "startTime": cursor,
                "endTime": end_ms,
                "limit": 1500,
            },
        )
        if not data:
            break

        last_close_ms = int(data[-1][6])
        for row in data:
            close_time_ms = int(row[6])
            close_price = float(row[4])
            results.append((close_time_ms, close_price))

        next_cursor = last_close_ms + 1
        if next_cursor <= cursor:
            break
        cursor = next_cursor

    return results


def fetch_futures_agg_trades(
    *,
    symbol: str,
    start_ms: int,
    end_ms: int,
) -> list[tuple[int, float]]:
    if end_ms <= start_ms:
        raise ValueError("end_time 必须大于 start_time")

    cursor = start_ms
    results: list[tuple[int, float]] = []
    safe_guard = 0

    while cursor < end_ms and safe_guard < 100000:
        safe_guard += 1
        data = _http_get_json(
            "/fapi/v1/aggTrades",
            {
                "symbol": symbol,
                "startTime": cursor,
                "endTime": end_ms,
                "limit": 1000,
            },
        )
        if not data:
            break

        max_ts = cursor
        for row in data:
            ts = int(row["T"])
            if ts > end_ms:
                continue
            price = float(row["p"])
            results.append((ts, price))
            if ts > max_ts:
                max_ts = ts

        next_cursor = max_ts + 1
        if next_cursor <= cursor:
            break
        cursor = next_cursor

    return results


def to_medium_precision(agg_trades: list[tuple[int, float]]) -> list[tuple[int, float]]:
    by_second_last_price: dict[int, float] = {}
    for ts_ms, price in agg_trades:
        second_bucket = (ts_ms // 1000) * 1000
        by_second_last_price[second_bucket] = price
    return sorted(by_second_last_price.items(), key=lambda item: item[0])


def load_futures_prices(
    *,
    symbol: str,
    start_ms: int,
    end_ms: int,
    precision: Precision,
    cache_dir: str | None = None,
    use_local_cache: bool = True,
    prefer_vision_bulk: bool = False,
    allow_api_fallback: bool = True,
) -> list[tuple[int, float]]:
    if end_ms <= start_ms:
        raise ValueError("end_time 必须大于 start_time")

    if not use_local_cache:
        if not allow_api_fallback:
            raise ValueError("use_local_cache=False 时必须允许 API 拉取")
        return _fetch_points_by_precision(
            symbol=symbol,
            precision=precision,
            start_ms=start_ms,
            end_ms=end_ms,
        )

    resolved_cache_dir = Path(cache_dir) if cache_dir else _default_cache_dir()
    all_points: list[tuple[int, float]] = []

    day_cursor = _day_start_ms(start_ms)
    while day_cursor <= end_ms:
        day_end = day_cursor + DAY_MS - 1
        seg_start = max(start_ms, day_cursor)
        seg_end = min(end_ms, day_end)

        day_file = _day_file_path(resolved_cache_dir, symbol, precision, day_cursor)
        day_payload = _load_day_cache(day_file, symbol=symbol, precision=precision, day_start_ms=day_cursor)
        covered_intervals = day_payload.get("intervals", [])

        if prefer_vision_bulk and precision in {"medium", "high"}:
            missing_before_vision = _missing_intervals(seg_start, seg_end, covered_intervals)
            if missing_before_vision:
                vision_points_raw = _load_vision_agg_trades_day(symbol=symbol, day_start_ms=day_cursor)
                projected = _project_vision_points_for_precision(vision_points_raw, precision=precision)
                in_range = [(ts, price) for ts, price in projected if seg_start <= ts <= seg_end]
                if in_range:
                    day_payload["points"].extend([[int(ts), float(price)] for ts, price in in_range])
                    day_payload["intervals"].append([int(in_range[0][0]), int(in_range[-1][0])])
                    covered_intervals = day_payload.get("intervals", [])

        missing = _missing_intervals(seg_start, seg_end, covered_intervals)
        if not allow_api_fallback:
            missing = []
        for miss_start, miss_end in missing:
            fetched = _fetch_points_by_precision(
                symbol=symbol,
                precision=precision,
                start_ms=miss_start,
                end_ms=miss_end,
            )
            filtered_points = [
                [int(ts), float(price)]
                for ts, price in fetched
                if miss_start <= int(ts) <= miss_end
            ]
            day_payload["points"].extend(filtered_points)
            day_payload["intervals"].append([miss_start, miss_end])

        if missing or (prefer_vision_bulk and precision in {"medium", "high"}):
            _save_day_cache(day_file, day_payload)

        for ts, price in day_payload.get("points", []):
            if seg_start <= int(ts) <= seg_end:
                all_points.append((int(ts), float(price)))

        day_cursor += DAY_MS

    all_points.sort(key=lambda item: item[0])
    return all_points


def import_vision_then_api_fill(
    *,
    symbol: str,
    precision: Precision,
    start_time: str | int | float,
    end_time: str | int | float,
    cache_dir: str | None = None,
) -> dict:
    start_ms = parse_time_to_ms(start_time)
    end_ms = parse_time_to_ms(end_time)
    symbol = symbol.upper().strip()
    if precision not in {"medium", "high"}:
        raise ValueError("vision 导入仅支持 medium/high（aggTrades来源）")

    points = load_futures_prices(
        symbol=symbol,
        start_ms=start_ms,
        end_ms=end_ms,
        precision=precision,
        cache_dir=cache_dir,
        use_local_cache=True,
        prefer_vision_bulk=True,
        allow_api_fallback=True,
    )

    coverage = list_cache_coverage(
        cache_dir=cache_dir,
        symbol=symbol,
        precision=precision,
    )
    return {
        "symbol": symbol,
        "precision": precision,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "downloaded_or_loaded_points": len(points),
        "cache": coverage,
    }


def run_binance_futures_backtest(
    *,
    config: GridConfig,
    symbol: str,
    start_time: str | int | float,
    end_time: str | int | float,
    precision: Precision,
    enable_fee: bool = False,
    fee_rate: float = 0.0,
    enable_funding: bool = False,
    funding_rate: float = 0.0,
    cache_dir: str | None = None,
    use_local_cache: bool = True,
    prefer_vision_bulk: bool = True,
    allow_api_fallback: bool = True,
) -> dict:
    start_ms = parse_time_to_ms(start_time)
    end_ms = parse_time_to_ms(end_time)
    symbol = symbol.upper().strip()

    points = load_futures_prices(
        symbol=symbol,
        start_ms=start_ms,
        end_ms=end_ms,
        precision=precision,
        cache_dir=cache_dir,
        use_local_cache=use_local_cache,
        prefer_vision_bulk=prefer_vision_bulk,
        allow_api_fallback=allow_api_fallback,
    )

    if not points:
        raise ValueError("指定时间范围无可用历史数据")

    trader = GridTrader(config)

    if fee_rate < 0:
        raise ValueError("fee_rate 不能小于 0")
    if funding_rate < 0:
        raise ValueError("funding_rate 不能小于 0")

    timeline: list[tuple[int, float, float]] = []
    for ts, price in points:
        trader.on_price(price)
        timeline.append((ts, trader.position, price))

    fee_cost = 0.0
    if enable_fee and fee_rate > 0:
        fee_cost = sum(float(trade["price"]) * float(trade["qty"]) * fee_rate for trade in trader.trades)

    funding_cost = 0.0
    if enable_funding and funding_rate > 0:
        funding_cost = sum(abs(position) * price * funding_rate for _, position, price in timeline)

    total_cost = fee_cost + funding_cost
    snapshot = trader.snapshot()

    mark_price = snapshot["last_price"]
    adjusted_cash = trader.cash - total_cost
    adjusted_equity = adjusted_cash + trader.position * mark_price
    snapshot["cash"] = round(adjusted_cash, 6)
    snapshot["equity"] = round(adjusted_equity, 6)

    snapshot["backtest"] = {
        "exchange": "binance_futures",
        "symbol": symbol,
        "precision": precision,
        "cost_model": {
            "enable_fee": enable_fee,
            "fee_rate": fee_rate,
            "enable_funding": enable_funding,
            "funding_rate": funding_rate,
            "fee_cost": round(fee_cost, 6),
            "funding_cost": round(funding_cost, 6),
            "total_cost": round(total_cost, 6),
        },
        "cache": {
            "enabled": use_local_cache,
            "cache_dir": str(Path(cache_dir) if cache_dir else _default_cache_dir()),
            "prefer_vision_bulk": prefer_vision_bulk,
            "allow_api_fallback": allow_api_fallback,
        },
        "start_ms": start_ms,
        "end_ms": end_ms,
        "data_points": len(points),
        "first_point": {"ts": points[0][0], "price": round(points[0][1], 6)},
        "last_point": {"ts": points[-1][0], "price": round(points[-1][1], 6)},
    }
    snapshot["ticks"] = [
        {"tick": idx + 1, "price": round(price, 6), "ts": ts}
        for idx, (ts, price) in enumerate(points[-200:])
    ]
    snapshot["config"] = asdict(config)
    return snapshot
