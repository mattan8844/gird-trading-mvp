from datetime import datetime, timezone
import json
import pyarrow as pa
import pyarrow.parquet as pq

import pytest

from grid_trading.binance_backtest import (
    clear_cache_day,
    fetch_futures_agg_trades,
    import_vision_then_api_fill,
    list_cache_coverage,
    load_futures_prices,
    parse_time_to_ms,
    run_binance_futures_backtest,
    to_medium_precision,
)
from grid_trading.engine import GridConfig


def test_parse_time_to_ms_supports_iso_and_number():
    assert parse_time_to_ms(1704067200000) == 1704067200000
    assert parse_time_to_ms("1704067200000") == 1704067200000
    iso = "2024-01-01T00:00:00Z"
    expected = int(datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
    assert parse_time_to_ms(iso) == expected


def test_to_medium_precision_groups_by_second_last_price_wins():
    agg = [
        (1001, 10.0),
        (1500, 11.0),
        (2100, 12.0),
        (2900, 13.0),
    ]
    out = to_medium_precision(agg)
    assert out == [(1000, 11.0), (2000, 13.0)]


def test_fetch_futures_agg_trades_paginates_by_time(monkeypatch):
    calls = []

    def fake_get(_path, params):
        calls.append(params["startTime"])
        if len(calls) == 1:
            return [
                {"T": 1000, "p": "10"},
                {"T": 1001, "p": "11"},
            ]
        if len(calls) == 2:
            return [{"T": 1002, "p": "12"}]
        return []

    monkeypatch.setattr("grid_trading.binance_backtest._http_get_json", fake_get)
    out = fetch_futures_agg_trades(symbol="BTCUSDT", start_ms=1000, end_ms=2000)
    assert out == [(1000, 10.0), (1001, 11.0), (1002, 12.0)]
    assert calls[:2] == [1000, 1002]


def test_load_futures_prices_precision_switch(monkeypatch):
    monkeypatch.setattr(
        "grid_trading.binance_backtest.fetch_futures_klines",
        lambda **_: [(1000, 10.0), (2000, 11.0)],
    )
    monkeypatch.setattr(
        "grid_trading.binance_backtest.fetch_futures_agg_trades",
        lambda **_: [(1000, 10.0), (1100, 11.0), (2000, 12.0)],
    )

    coarse = load_futures_prices(symbol="BTCUSDT", start_ms=1000, end_ms=2000, precision="coarse")
    medium = load_futures_prices(symbol="BTCUSDT", start_ms=1000, end_ms=2000, precision="medium")
    high = load_futures_prices(symbol="BTCUSDT", start_ms=1000, end_ms=2000, precision="high")

    assert coarse == [(1000, 10.0), (2000, 11.0)]
    assert medium == [(1000, 11.0), (2000, 12.0)]
    assert high == [(1000, 10.0), (1100, 11.0), (2000, 12.0)]


def test_run_binance_futures_backtest_returns_snapshot(monkeypatch):
    monkeypatch.setattr(
        "grid_trading.binance_backtest.load_futures_prices",
        lambda **_: [(1000, 100.0), (2000, 99.0), (3000, 106.0)],
    )

    result = run_binance_futures_backtest(
        config=GridConfig(lower=95, upper=105, levels=3, order_size=1, initial_cash=10000),
        symbol="btcusdt",
        start_time=1000,
        end_time=4000,
        precision="coarse",
    )

    assert result["backtest"]["symbol"] == "BTCUSDT"
    assert result["backtest"]["data_points"] == 3
    assert result["tick_count"] == 3
    assert len(result["ticks"]) == 3


def test_run_binance_futures_backtest_with_fee_and_funding(monkeypatch):
    monkeypatch.setattr(
        "grid_trading.binance_backtest.load_futures_prices",
        lambda **_: [(1000, 101.0), (2000, 99.0), (3000, 103.0)],
    )

    result = run_binance_futures_backtest(
        config=GridConfig(lower=95, upper=105, levels=3, order_size=1, initial_cash=10000),
        symbol="BTCUSDT",
        start_time=1000,
        end_time=4000,
        precision="high",
        enable_fee=True,
        fee_rate=0.001,
        enable_funding=True,
        funding_rate=0.0005,
    )

    cost_model = result["backtest"]["cost_model"]
    assert cost_model["enable_fee"] is True
    assert cost_model["enable_funding"] is True
    assert cost_model["fee_cost"] > 0
    assert cost_model["funding_cost"] > 0
    assert cost_model["total_cost"] == pytest.approx(cost_model["fee_cost"] + cost_model["funding_cost"])


def test_negative_fee_or_funding_rate_raises(monkeypatch):
    monkeypatch.setattr(
        "grid_trading.binance_backtest.load_futures_prices",
        lambda **_: [(1000, 100.0), (2000, 101.0)],
    )

    with pytest.raises(ValueError):
        run_binance_futures_backtest(
            config=GridConfig(),
            symbol="BTCUSDT",
            start_time=1000,
            end_time=2000,
            precision="coarse",
            enable_fee=True,
            fee_rate=-0.001,
        )

    with pytest.raises(ValueError):
        run_binance_futures_backtest(
            config=GridConfig(),
            symbol="BTCUSDT",
            start_time=1000,
            end_time=2000,
            precision="coarse",
            enable_funding=True,
            funding_rate=-0.001,
        )


def test_load_futures_prices_creates_cache_file(tmp_path, monkeypatch):
    calls = []

    def fake_fetch(**kwargs):
        calls.append((kwargs["start_ms"], kwargs["end_ms"]))
        return [(kwargs["start_ms"], 10.0), (kwargs["end_ms"], 11.0)]

    monkeypatch.setattr("grid_trading.binance_backtest._fetch_points_by_precision", fake_fetch)

    out = load_futures_prices(
        symbol="BTCUSDT",
        start_ms=1000,
        end_ms=2000,
        precision="coarse",
        cache_dir=str(tmp_path),
        use_local_cache=True,
    )

    assert out == [(1000, 10.0), (2000, 11.0)]
    assert calls == [(1000, 2000)]

    day_file = tmp_path / "BTCUSDT" / "coarse" / "1970-01-01.parquet"
    meta_file = tmp_path / "BTCUSDT" / "coarse" / "1970-01-01.meta.json"
    assert day_file.exists()
    assert meta_file.exists()
    payload = json.loads(meta_file.read_text(encoding="utf-8"))
    assert payload["intervals"] == [[1000, 2000]]

    table = pq.read_table(day_file)
    assert table.num_rows == 2


def test_load_futures_prices_only_downloads_missing_segments(tmp_path, monkeypatch):
    day_dir = tmp_path / "BTCUSDT" / "coarse"
    day_dir.mkdir(parents=True, exist_ok=True)
    day_file = day_dir / "1970-01-01.parquet"
    meta_file = day_dir / "1970-01-01.meta.json"
    pq.write_table(
        pa.table({"ts": [1000, 1200, 1400], "price": [10.0, 11.0, 12.0]}),
        day_file,
    )
    meta_file.write_text(
        json.dumps(
            {
                "symbol": "BTCUSDT",
                "precision": "coarse",
                "day_start_ms": 0,
                "intervals": [[1000, 1400]],
                "point_count": 3,
            }
        ),
        encoding="utf-8",
    )

    calls = []

    def fake_fetch(**kwargs):
        calls.append((kwargs["start_ms"], kwargs["end_ms"]))
        return [(1600, 13.0), (1800, 14.0), (2000, 15.0)]

    monkeypatch.setattr("grid_trading.binance_backtest._fetch_points_by_precision", fake_fetch)

    out = load_futures_prices(
        symbol="BTCUSDT",
        start_ms=1000,
        end_ms=2000,
        precision="coarse",
        cache_dir=str(tmp_path),
        use_local_cache=True,
    )

    assert calls == [(1401, 2000)]
    assert out == [
        (1000, 10.0),
        (1200, 11.0),
        (1400, 12.0),
        (1600, 13.0),
        (1800, 14.0),
        (2000, 15.0),
    ]

    payload = json.loads(meta_file.read_text(encoding="utf-8"))
    assert payload["intervals"] == [[1000, 2000]]


def test_run_binance_futures_backtest_empty_data_raises(monkeypatch):
    monkeypatch.setattr("grid_trading.binance_backtest.load_futures_prices", lambda **_: [])

    with pytest.raises(ValueError):
        run_binance_futures_backtest(
            config=GridConfig(),
            symbol="BTCUSDT",
            start_time=1000,
            end_time=2000,
            precision="high",
        )


def test_list_cache_coverage_and_clear_cache_day(tmp_path):
    day_dir = tmp_path / "BTCUSDT" / "medium"
    day_dir.mkdir(parents=True, exist_ok=True)
    day_file = day_dir / "2024-01-01.parquet"
    meta_file = day_dir / "2024-01-01.meta.json"

    pq.write_table(pa.table({"ts": [1704067200000], "price": [42000.0]}), day_file)
    meta_file.write_text(
        json.dumps(
            {
                "symbol": "BTCUSDT",
                "precision": "medium",
                "day_start_ms": 1704067200000,
                "intervals": [[1704067200000, 1704070799000]],
                "point_count": 1,
            }
        ),
        encoding="utf-8",
    )

    view = list_cache_coverage(
        cache_dir=str(tmp_path),
        symbol="BTCUSDT",
        precision="medium",
        day="2024-01-01",
    )
    assert view["count"] == 1
    assert view["items"][0]["intervals"] == [[1704067200000, 1704070799000]]

    clear_result = clear_cache_day(
        cache_dir=str(tmp_path),
        symbol="BTCUSDT",
        precision="medium",
        day="2024-01-01",
    )
    assert clear_result["removed"] is True
    assert not day_file.exists()
    assert not meta_file.exists()


def test_clear_cache_day_invalid_precision_raises():
    with pytest.raises(ValueError):
        clear_cache_day(symbol="BTCUSDT", precision="1m", day="2024-01-01")


def test_load_futures_prices_vision_first_then_api_fill(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "grid_trading.binance_backtest._load_vision_agg_trades_day",
        lambda **_: [(1000, 10.0), (1200, 11.0)],
    )

    api_calls = []

    def fake_api_fetch(**kwargs):
        api_calls.append((kwargs["start_ms"], kwargs["end_ms"]))
        return [(1500, 12.0), (2000, 13.0)]

    monkeypatch.setattr("grid_trading.binance_backtest._fetch_points_by_precision", fake_api_fetch)

    out = load_futures_prices(
        symbol="BTCUSDT",
        start_ms=1000,
        end_ms=2000,
        precision="high",
        cache_dir=str(tmp_path),
        use_local_cache=True,
        prefer_vision_bulk=True,
        allow_api_fallback=True,
    )

    assert out == [(1000, 10.0), (1200, 11.0), (1500, 12.0), (2000, 13.0)]
    assert api_calls == [(1201, 2000)]


def test_import_vision_then_api_fill_returns_summary(monkeypatch):
    monkeypatch.setattr(
        "grid_trading.binance_backtest.load_futures_prices",
        lambda **_: [(1000, 10.0), (1200, 11.0)],
    )
    monkeypatch.setattr(
        "grid_trading.binance_backtest.list_cache_coverage",
        lambda **_: {"cache_dir": "data/binance_futures", "count": 1, "items": []},
    )

    result = import_vision_then_api_fill(
        symbol="btcusdt",
        precision="high",
        start_time=1000,
        end_time=2000,
    )

    assert result["symbol"] == "BTCUSDT"
    assert result["downloaded_or_loaded_points"] == 2
    assert result["cache"]["count"] == 1
