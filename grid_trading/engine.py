from __future__ import annotations

from dataclasses import asdict, dataclass
import random
from typing import Any


@dataclass
class GridConfig:
    lower: float = 90.0
    upper: float = 110.0
    levels: int = 11
    order_size: float = 1.0
    initial_cash: float = 10000.0
    debounce_ticks: int = 0

    def validate(self) -> None:
        if self.lower <= 0 or self.upper <= 0:
            raise ValueError("lower/upper 必须大于 0")
        if self.upper <= self.lower:
            raise ValueError("upper 必须大于 lower")
        if self.levels < 2:
            raise ValueError("levels 至少为 2")
        if self.order_size <= 0:
            raise ValueError("order_size 必须大于 0")
        if self.initial_cash < 0:
            raise ValueError("initial_cash 不能小于 0")
        if self.debounce_ticks < 0:
            raise ValueError("debounce_ticks 不能小于 0")


def generate_random_walk(
    *,
    start_price: float,
    steps: int,
    volatility: float = 0.01,
    seed: int | None = None,
) -> list[float]:
    if start_price <= 0:
        raise ValueError("start_price 必须大于 0")
    if steps < 1:
        raise ValueError("steps 必须 >= 1")
    if volatility <= 0:
        raise ValueError("volatility 必须大于 0")

    rng = random.Random(seed)
    prices = [start_price]
    for _ in range(steps - 1):
        shock = rng.gauss(0, volatility)
        next_price = max(0.0001, prices[-1] * (1 + shock))
        prices.append(next_price)
    return prices


class GridTrader:
    def __init__(self, config: GridConfig):
        config.validate()
        self.config = config
        self.grid_lines = self._build_grid_lines()
        self.cash = config.initial_cash
        self.position = 0.0
        self.last_price: float | None = None
        self.tick_count = 0
        self.trades: list[dict[str, Any]] = []
        self.ticks: list[dict[str, float | int]] = []
        self.last_trade_tick_by_line: dict[float, int] = {}
        self.grid_index_by_line = {line: idx for idx, line in enumerate(self.grid_lines)}
        self.open_pair_targets_by_buy_line: dict[float, float] = {}

    def _build_grid_lines(self) -> list[float]:
        step = (self.config.upper - self.config.lower) / (self.config.levels - 1)
        return [self.config.lower + i * step for i in range(self.config.levels)]

    def _line_available(self, line_price: float) -> bool:
        if self.config.debounce_ticks == 0:
            return True
        last_tick = self.last_trade_tick_by_line.get(line_price)
        if last_tick is None:
            return True
        return (self.tick_count - last_tick) > self.config.debounce_ticks

    def _next_grid_line(self, line_price: float) -> float | None:
        idx = self.grid_index_by_line[line_price]
        if idx + 1 >= len(self.grid_lines):
            return None
        return self.grid_lines[idx + 1]

    def _prev_grid_line(self, line_price: float) -> float | None:
        idx = self.grid_index_by_line[line_price]
        if idx == 0:
            return None
        return self.grid_lines[idx - 1]

    def _buy(self, price: float) -> None:
        if price in self.open_pair_targets_by_buy_line:
            return
        target_price = self._next_grid_line(price)
        if target_price is None:
            return
        if not self._line_available(price):
            return
        cost = price * self.config.order_size
        if self.cash >= cost:
            self.cash -= cost
            self.position += self.config.order_size
            self.open_pair_targets_by_buy_line[price] = target_price
            self.last_trade_tick_by_line[price] = self.tick_count
            self.trades.append(
                {
                    "tick": self.tick_count,
                    "side": "BUY",
                    "price": round(price, 6),
                    "target": round(target_price, 6),
                    "qty": self.config.order_size,
                }
            )

    def _sell(self, price: float) -> None:
        buy_line = self._prev_grid_line(price)
        if buy_line is None:
            return
        if self.open_pair_targets_by_buy_line.get(buy_line) != price:
            return
        if not self._line_available(price):
            return
        if self.position >= self.config.order_size:
            self.cash += price * self.config.order_size
            self.position -= self.config.order_size
            self.open_pair_targets_by_buy_line.pop(buy_line, None)
            self.last_trade_tick_by_line[price] = self.tick_count
            self.last_trade_tick_by_line[buy_line] = self.tick_count
            self.trades.append(
                {
                    "tick": self.tick_count,
                    "side": "SELL",
                    "price": round(price, 6),
                    "qty": self.config.order_size,
                }
            )

    def on_price(self, price: float) -> None:
        if price <= 0:
            raise ValueError("price 必须大于 0")

        self.tick_count += 1
        self.ticks.append({"tick": self.tick_count, "price": round(price, 6)})
        if len(self.ticks) > 500:
            self.ticks = self.ticks[-500:]
        if self.last_price is None:
            self.last_price = price
            return

        prev = self.last_price

        if price < prev:
            crossed = [line for line in self.grid_lines if price < line <= prev]
            for line in sorted(crossed, reverse=True):
                self._buy(line)
        elif price > prev:
            crossed = [line for line in self.grid_lines if prev < line <= price]
            for line in sorted(crossed):
                self._sell(line)

        self.last_price = price

    def run_prices(self, prices: list[float]) -> None:
        for price in prices:
            self.on_price(price)

    def snapshot(self) -> dict[str, Any]:
        mark_price = self.last_price or self.grid_lines[len(self.grid_lines) // 2]
        equity = self.cash + self.position * mark_price
        return {
            "config": asdict(self.config),
            "grid_lines": [round(x, 6) for x in self.grid_lines],
            "tick_count": self.tick_count,
            "last_price": round(mark_price, 6),
            "cash": round(self.cash, 6),
            "position": round(self.position, 6),
            "equity": round(equity, 6),
            "trade_count": len(self.trades),
            "trades": self.trades[-100:],
            "ticks": self.ticks[-200:],
        }
