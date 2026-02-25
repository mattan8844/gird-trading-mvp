from __future__ import annotations

from flask import abort
from flask import Flask, jsonify, request, send_from_directory

from grid_trading import (
    GridConfig,
    GridTrader,
    clear_cache_day,
    generate_random_walk,
    import_vision_then_api_fill,
    list_cache_coverage,
    run_binance_futures_backtest,
)

app = Flask(__name__, static_folder="static")

trader = GridTrader(GridConfig())


def _parse_config(payload: dict) -> GridConfig:
    config = GridConfig(
        lower=float(payload.get("lower", 90)),
        upper=float(payload.get("upper", 110)),
        levels=int(payload.get("levels", 11)),
        order_size=float(payload.get("order_size", 1)),
        initial_cash=float(payload.get("initial_cash", 10000)),
        debounce_ticks=int(payload.get("debounce_ticks", 0)),
    )
    config.validate()
    return config


@app.get("/")
def home():
    return send_from_directory("static", "index.html")


@app.get("/api/state")
def state():
    return jsonify(trader.snapshot())


@app.post("/api/reset")
def reset():
    global trader
    payload = request.get_json(silent=True) or {}
    try:
        config = _parse_config(payload)
        trader = GridTrader(config)
        return jsonify(trader.snapshot())
    except ValueError as error:
        return jsonify({"description": str(error)}), 400


@app.post("/api/tick")
def tick():
    payload = request.get_json(force=True)
    price = float(payload["price"])
    trader.on_price(price)
    return jsonify(trader.snapshot())


@app.post("/api/simulate")
def simulate():
    payload = request.get_json(silent=True) or {}
    steps = int(payload.get("steps", 200))
    volatility = float(payload.get("volatility", 0.01))
    seed = payload.get("seed")
    start_price = float(payload.get("start_price", trader.last_price or trader.grid_lines[len(trader.grid_lines) // 2]))

    prices = generate_random_walk(
        start_price=start_price,
        steps=steps,
        volatility=volatility,
        seed=int(seed) if seed is not None else None,
    )
    trader.run_prices(prices)
    snapshot = trader.snapshot()
    snapshot["simulated_prices"] = [round(p, 6) for p in prices[:200]]
    snapshot["simulated_count"] = len(prices)
    return jsonify(snapshot)


@app.post("/api/backtest/binance")
def backtest_binance():
    payload = request.get_json(silent=True) or {}
    symbol = str(payload.get("symbol", "BTCUSDT"))
    precision = str(payload.get("precision", "coarse"))
    start_time = payload.get("start_time")
    end_time = payload.get("end_time")
    enable_fee = bool(payload.get("enable_fee", False))
    fee_rate = float(payload.get("fee_rate", 0.0))
    enable_funding = bool(payload.get("enable_funding", False))
    funding_rate = float(payload.get("funding_rate", 0.0))
    use_local_cache = bool(payload.get("use_local_cache", True))
    cache_dir = payload.get("cache_dir")
    prefer_vision_bulk = bool(payload.get("prefer_vision_bulk", True))
    allow_api_fallback = bool(payload.get("allow_api_fallback", True))

    if start_time is None or end_time is None:
        abort(400, description="start_time 和 end_time 必填")

    try:
        config = _parse_config(payload)
        snapshot = run_binance_futures_backtest(
            config=config,
            symbol=symbol,
            start_time=start_time,
            end_time=end_time,
            precision=precision,
            enable_fee=enable_fee,
            fee_rate=fee_rate,
            enable_funding=enable_funding,
            funding_rate=funding_rate,
            use_local_cache=use_local_cache,
            cache_dir=str(cache_dir) if cache_dir else None,
            prefer_vision_bulk=prefer_vision_bulk,
            allow_api_fallback=allow_api_fallback,
        )
        return jsonify(snapshot)
    except ValueError as error:
        return jsonify({"description": str(error)}), 400


@app.post("/api/cache/import/vision")
def cache_import_vision_then_fill():
    payload = request.get_json(silent=True) or {}
    symbol = str(payload.get("symbol", "BTCUSDT"))
    precision = str(payload.get("precision", "high"))
    start_time = payload.get("start_time")
    end_time = payload.get("end_time")
    cache_dir = payload.get("cache_dir")

    if start_time is None or end_time is None:
        return jsonify({"description": "start_time 和 end_time 必填"}), 400
    try:
        result = import_vision_then_api_fill(
            symbol=symbol,
            precision=precision,
            start_time=start_time,
            end_time=end_time,
            cache_dir=str(cache_dir) if cache_dir else None,
        )
        return jsonify(result)
    except ValueError as error:
        return jsonify({"description": str(error)}), 400


@app.get("/api/cache/coverage")
def cache_coverage():
    symbol = request.args.get("symbol")
    precision = request.args.get("precision")
    day = request.args.get("day")
    cache_dir = request.args.get("cache_dir")
    try:
        result = list_cache_coverage(
            symbol=symbol,
            precision=precision,
            day=day,
            cache_dir=cache_dir,
        )
        return jsonify(result)
    except ValueError as error:
        return jsonify({"description": str(error)}), 400


@app.post("/api/cache/clear")
def cache_clear():
    payload = request.get_json(silent=True) or {}
    symbol = payload.get("symbol")
    precision = payload.get("precision")
    day = payload.get("day")
    cache_dir = payload.get("cache_dir")
    if not symbol or not precision or not day:
        return jsonify({"description": "symbol、precision、day 必填"}), 400
    try:
        result = clear_cache_day(
            symbol=str(symbol),
            precision=str(precision),
            day=str(day),
            cache_dir=str(cache_dir) if cache_dir else None,
        )
        return jsonify(result)
    except ValueError as error:
        return jsonify({"description": str(error)}), 400


if __name__ == "__main__":
    app.run(debug=True)
