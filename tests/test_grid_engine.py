import pytest

from grid_trading import GridConfig, GridTrader, generate_random_walk


def test_grid_lines_are_evenly_built():
    trader = GridTrader(GridConfig(lower=90, upper=110, levels=11))
    assert trader.grid_lines[0] == 90
    assert trader.grid_lines[-1] == 110
    assert trader.grid_lines[1] - trader.grid_lines[0] == pytest.approx(2.0)


def test_down_crossing_buys_and_up_crossing_sells():
    trader = GridTrader(GridConfig(lower=90, upper=110, levels=11, order_size=1, initial_cash=10000))
    trader.on_price(100)
    trader.on_price(95)
    assert trader.position == 3
    assert [t["side"] for t in trader.trades[-3:]] == ["BUY", "BUY", "BUY"]

    trader.on_price(101)
    sells = [t for t in trader.trades if t["side"] == "SELL"]
    assert len(sells) == 2
    assert trader.position == 1

    trader.on_price(103)
    sells = [t for t in trader.trades if t["side"] == "SELL"]
    assert len(sells) == 3
    assert trader.position == 0


def test_flat_price_has_no_trade_after_init_tick():
    trader = GridTrader(GridConfig())
    trader.on_price(100)
    trader.on_price(100)
    trader.on_price(100)
    assert len(trader.trades) == 0


def test_random_walk_simulation_invariants():
    config = GridConfig(lower=80, upper=120, levels=9, order_size=0.5, initial_cash=5000)
    trader = GridTrader(config)

    prices = generate_random_walk(start_price=100, steps=500, volatility=0.015, seed=7)
    assert len(prices) == 500
    assert all(p > 0 for p in prices)

    trader.run_prices(prices)
    snap = trader.snapshot()

    assert snap["tick_count"] == 500
    assert snap["position"] >= 0
    assert snap["cash"] >= 0
    assert snap["equity"] >= 0


def test_invalid_config_raises():
    with pytest.raises(ValueError):
        GridTrader(GridConfig(lower=100, upper=90))
    with pytest.raises(ValueError):
        GridTrader(GridConfig(levels=1))
    with pytest.raises(ValueError):
        GridTrader(GridConfig(order_size=0))
    with pytest.raises(ValueError):
        GridTrader(GridConfig(debounce_ticks=-1))


def test_debounce_blocks_fast_flip_on_same_grid_line():
    trader = GridTrader(
        GridConfig(
            lower=98,
            upper=102,
            levels=3,
            order_size=1,
            initial_cash=10000,
            debounce_ticks=3,
        )
    )

    trader.on_price(101)
    trader.on_price(99)
    assert [t["side"] for t in trader.trades] == ["BUY"]
    assert trader.trades[0]["price"] == 100

    trader.on_price(103)
    assert [t["side"] for t in trader.trades] == ["BUY", "SELL"]
    assert [t["price"] for t in trader.trades] == [100, 102]

    trader.on_price(101)
    trader.on_price(99)
    assert [t["side"] for t in trader.trades] == ["BUY", "SELL"]

    trader.on_price(101)
    trader.on_price(99)
    assert [t["side"] for t in trader.trades] == ["BUY", "SELL", "BUY"]


def test_pair_requires_next_grid_to_exit_then_can_reenter_buy_line():
    trader = GridTrader(GridConfig(lower=95, upper=105, levels=3, order_size=1, initial_cash=10000))

    trader.on_price(101)
    trader.on_price(99)
    assert [t["side"] for t in trader.trades] == ["BUY"]
    assert [t["price"] for t in trader.trades] == [100]

    trader.on_price(101)
    assert [t["side"] for t in trader.trades] == ["BUY"]

    trader.on_price(106)
    assert [t["side"] for t in trader.trades] == ["BUY", "SELL"]
    assert [t["price"] for t in trader.trades] == [100, 105]

    trader.on_price(104)
    trader.on_price(99)
    assert [t["side"] for t in trader.trades] == ["BUY", "SELL", "BUY"]
    assert [t["price"] for t in trader.trades] == [100, 105, 100]


def test_debounce_applies_to_reentry_after_pair_close():
    trader = GridTrader(
        GridConfig(lower=98, upper=102, levels=3, order_size=1, initial_cash=10000, debounce_ticks=3)
    )

    trader.on_price(101)
    trader.on_price(99)
    trader.on_price(103)
    assert [t["side"] for t in trader.trades] == ["BUY", "SELL"]
    assert [t["price"] for t in trader.trades] == [100, 102]

    trader.on_price(101)
    trader.on_price(99)
    assert [t["side"] for t in trader.trades] == ["BUY", "SELL"]

    trader.on_price(101)
    trader.on_price(99)
    assert [t["side"] for t in trader.trades] == ["BUY", "SELL", "BUY"]
    assert trader.trades[-1]["price"] == 100
