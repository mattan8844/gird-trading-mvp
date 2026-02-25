# Minimal Crypto Grid Trading MVP

一个最简可运行的网格交易示例：

- 后端：Python + Flask
- 前端：原生 Web UI
- 核心：可测试的网格交易逻辑
- 验证：`pytest` 单元测试（含随机价格游走模拟）

## 1. 安装与运行

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

浏览器打开：`http://127.0.0.1:5000`

## 2. 运行测试

```bash
pytest -q
```

## 2.1 Binance 期货历史回测

Web UI 中可直接配置并触发 Binance Futures 历史回测：

- `symbol`：如 `BTCUSDT`
- `start` / `end`：时间范围（前端会转 UTC）
- `precision`：
	- `coarse`：`1m` K 线收盘价
	- `medium`：`aggTrades` 聚合到 `1s`
	- `high`：`aggTrades` 逐条成交
- `enable_fee` + `fee_rate`：是否开启手续费扣减（按每笔成交名义价值 * 费率）
- `enable_funding` + `funding_rate`：是否开启简化资金费率扣减（按每个数据点持仓名义价值 * 费率）
- `use_local_cache` + `cache_dir`：是否启用本地缓存与缓存目录（默认启用，默认目录 `data/binance_futures`）
- `prefer_vision_bulk`：回测时优先从 `data.binance.vision` 批量导入（仅 `medium/high`）
- `allow_api_fallback`：vision 导入后是否允许通过 API 补齐缺失区间

### 本地数据管理策略（已实现）

- 按 `symbol/precision/UTC日期` 分文件存储（Parquet + sidecar metadata），例如：
	- `data/binance_futures/BTCUSDT/high/2024-01-01.parquet`
	- `data/binance_futures/BTCUSDT/high/2024-01-01.meta.json`
- `parquet` 保存列式价格点（`ts`, `price`）
- `meta.json` 保存区间索引与元信息：
	- `intervals`：该日内已覆盖的数据时间段（毫秒）
	- `point_count`：该日点数量
- 回测请求时：
	- 如果本地已有完整覆盖区间：直接读取本地
	- 如果只有部分覆盖：仅下载缺失区间
	- 新数据会与旧数据自动合并并重排

后端接口：`POST /api/backtest/binance`

缓存管理接口：

- `GET /api/cache/coverage?symbol=BTCUSDT&precision=high&day=2024-01-01&cache_dir=data/binance_futures`
	- 查看指定条件下缓存覆盖区间（`intervals`）与点数（`point_count`）
- `POST /api/cache/clear`
	- 清理指定 `symbol + precision + day` 的缓存文件
	- 请求体示例：

```json
{
	"symbol": "BTCUSDT",
	"precision": "high",
	"day": "2024-01-01",
	"cache_dir": "data/binance_futures"
}
```

- `POST /api/cache/import/vision`
	- 优先从 `data.binance.vision` 批量导入，再走 API 增量补齐
	- 请求体示例：

```json
{
	"symbol": "BTCUSDT",
	"precision": "high",
	"start_time": "2024-01-01T00:00:00Z",
	"end_time": "2024-01-02T00:00:00Z",
	"cache_dir": "data/binance_futures"
}
```

请求示例：

```json
{
	"symbol": "BTCUSDT",
	"start_time": "2024-01-01T00:00:00Z",
	"end_time": "2024-01-02T00:00:00Z",
	"precision": "medium",
	"enable_fee": true,
	"fee_rate": 0.0004,
	"enable_funding": false,
	"funding_rate": 0.0001,
	"lower": 42000,
	"upper": 46000,
	"levels": 9,
	"order_size": 0.001,
	"initial_cash": 10000,
	"debounce_ticks": 2
}
```

## 3. 核心思路

`GridTrader` 在价格穿越网格线时执行交易：

- 价格向下穿越网格线：在该网格线买入
- 每一笔买入只在“上一条网格线”卖出（例如买在 100，则按网格步长在上一级如 105 卖出）
- 同一买入网格线在该笔仓位未卖出前，不会重复开仓
- `debounce_ticks`：同一网格线两次成交之间至少间隔的 tick 数，用于减少同价位来回刷单

测试覆盖：

- 网格构建边界
- 上下穿越触发行为
- 无价格变化不交易
- 随机游走下的全程不变量（持仓不负、价格轨迹长度正确、状态可计算）
