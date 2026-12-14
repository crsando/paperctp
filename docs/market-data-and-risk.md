# paperctp 数据源、全市场合约同步与持仓风险指标设计方案

> 创建日期：2026-12-12  
> 适用范围：`paperctp`（运行于 `thinklab` / `192.168.5.10`）与现有 `ctp.luajit/examples/watcher` + `QuestDB`（`192.168.5.18:9000`）数据基础设施的联动演进。

---

## 1. 现有基础设施实勘结论

经核查 `ctp.luajit/examples/watcher` 源码、`thinklab` 运行现场及 QuestDB（`192.168.5.18:9000`），当前已具备极佳的数据底座：

| 组件 | 实勘现状 | 可直接复用的价值 | 缺口 |
| --- | --- | --- | --- |
| **`watcher` 采集服务** | 在 `thinklab` 上常驻运行（`/home/ralmia/src/ctp.luajit/examples/watcher/entry.lua`），每天 `08:45` / `20:45` 自动登录真实 CTP 前置并拉取全市场期货合约、全量订阅 L1 行情 | 已有稳定的实盘 CTP Trader + MD 链路与定时调度 | `entry.lua` 调用 `query_instrument()` 后仅在内存中提取了 `exchanges[symbol]`，**未持久化合约元信息** |
| **QuestDB `ctp_tick`** | 已有 **6,079 万+ 行**全市场 L1 实时 Tick（`ts`, `symbol`, `trading_day`, `last_price`, `volume`, `turnover`, `open_interest`, `bid_price1/vol1`, `ask_price1/vol1`, `insert_at`） | 已覆盖全部 880+ 合约（包括 `IM2703`），支持 `LATEST ON ts PARTITION BY symbol` 毫秒级查询 | 尚无向 `paperctp` 转发/同步行情的 Feeder |
| **QuestDB `ctp_daily`** | 已有 **880 个合约**的每日快照（含 `exchange_id`, `pre_settlement_price`, `lower_limit_price`, `upper_limit_price`, `open/high/low/close/settlement_price`） | 提供权威涨跌停价、昨结价与每日 OHLC，可直接支撑涨跌停压力测试与日线沉淀 | 目前仅从 `2026-12-07` 起积累了约 1 周，算 60~250 日 VaR 需一次性冷启动回填历史日线 |
| **`paperctp` 服务端** | 仅支持启动时读取静态 `--market` JSON；`TICK` 每笔触发全量 SQLite 快照写入；`self.config` 哈希强绑定 `instruments` | 撮合、两阶段回报、账务与只读 WebUI 均已完备 | 需解耦动态合约表、`TICK` 写盘节流、单边涨跌停盘口校验 |

---

## 2. 总体架构：QuestDB 作为统一数据底座 + Feeder 解耦

保持 `paperctp` 核心“**只做撮合、账务、风控计算与展示，不直接耦合外部行情 SDK**”的原则，把 QuestDB 作为 `watcher`、`paperctp` 与后续回测/风控脚本之间的统一数据总线：

```text
                       ┌─────────────────────────────────────────────┐
                       │          QuestDB (192.168.5.18:9000)        │
                       │  • ctp_instrument (新增，盘前自动更新)       │
[CTP 实盘前置] ──▶ watcher ──▶  • ctp_tick       (已有，全市场实时 L1)   │
  (thinklab)           │  • ctp_daily      (已有，每日 OHLC/涨跌停)   │
                       │  • ctp_product_daily (新增，品种主连日线)    │
                       └──────────┬─────────────────────────┬────────┘
                                  │ HTTP SQL (只读同步)      │ 历史收益率
                                  ▼                         ▼
                       ┌─────────────────────────────────────────────┐
                       │         paperctp (thinklab:18614/18615)     │
                       │  • 热加载全市场合约表                        │
                       │  • 实时/准实时盘口同步 (可选旁路直推)        │
                       │  • 账簿撮合 + 历史净值 + 实时风控/VaR        │
                       └─────────────────────────────────────────────┘
```

---

## 3. 全市场 `instruments` 自动更新设计

### 3.1 为什么将 `ctp_instrument` 落在 QuestDB（而非本地散落文件）

1. **`watcher` 零额外链路成本**：`entry.lua` 每天 `08:45` 和 `20:45` 本就在调 `trader:query_instrument()`，且 `db_writer` 本就持有 QuestDB 连接；只需把返回的合约列表多写一张表。
2. **全生态共享与历史可追溯**：按 `(ts, symbol)` 分区并 `DEDUP UPSERT`，不仅 `paperctp` 可通过一条 HTTP SQL 拉取全市场最新合约，未来 `tradelog`、回测与历史归因也能查到“某一天某个合约的乘数和保证金率”。
3. **跨主机零同步摩擦**：无论 `paperctp` 跑在 `thinklab` 还是开发机 Mac 上，只要连得上 `192.168.5.18:9000`，启动即可拉齐最新全市场合约。

### 3.2 `ctp_instrument` 建表方案（QuestDB）

```sql
-- 每日合约元信息快照：每个合约每个交易日一行，重复启动按 (ts, symbol) 覆盖为最新。
CREATE TABLE IF NOT EXISTS ctp_instrument (
    ts TIMESTAMP,                    -- 交易日北京时间零点（与 ctp_daily 一致）
    symbol SYMBOL CAPACITY 4096,
    exchange_id SYMBOL,
    product_id SYMBOL,
    product_class SYMBOL,            -- '1'=Futures
    instrument_name STRING,
    volume_multiple LONG,            -- 合约乘数（如 IM=200, rb=10）
    price_tick DOUBLE,               -- 最小变动价位（如 IM=0.2, rb=1）
    long_margin_ratio DOUBLE,        -- 交易所多头基准保证金率（0 < r <= 1，无效/缺失为 NULL）
    short_margin_ratio DOUBLE,       -- 交易所空头基准保证金率（0 < r <= 1，无效/缺失为 NULL）
    open_date SYMBOL,                -- 上市日 YYYYMMDD
    expire_date SYMBOL,              -- 到期日 YYYYMMDD
    is_trading BOOLEAN,
    max_limit_order_volume LONG,
    max_market_order_volume LONG,
    position_date_type SYMBOL,       -- '1'=UseHistory（区分今昨仓）
    trading_day SYMBOL,              -- 查询时会话交易日 YYYYMMDD
    source SYMBOL,                   -- 数据来源 profile（如 simnow-7x24 / gtja-3）
    updated_at TIMESTAMP             -- 本次同步写入时间
) TIMESTAMP(ts) PARTITION BY YEAR WAL
DEDUP UPSERT KEYS(ts, symbol);
```

### 3.3 `watcher` 侧最小改动点

1. `ctp.luajit/examples/watcher/entry.lua`：
   - `start_all()` 在 `query_instrument()` 成功后，除 `set_exchanges` 外，增加 `service.call("db_writer", "write_instruments", instruments)`。
2. `ctp.luajit/examples/watcher/db_writer.lua`：
   - 新增 `S.write_instruments(instruments)`，使用当前 `trading_day` 对应的 `day_ts` 将每条 `CThostFtdcInstrumentField` 写入 `ctp_instrument` 并立即 `flush()`（全市场约 880 行，一次 HTTP ILP flush < 50ms）。
   - 对 `LongMarginRatio` / `ShortMarginRatio` 做范围清洗（`0 < r <= 1` 才写入，其余记 `NULL`，避免 CTP 填 `DBL_MAX` 污染数据）。

### 3.4 保证金率与手续费率的分层兜底策略

`ReqQryInstrument` 能一次性无流控拿到全市场 880+ 合约的**交易所、品种、乘数、最小变动价位**和大部分柜台的交易所基准保证金率；但期货公司加收后的保证金率与开平/平今手续费率需要单合约查询（受 CTP 1 次/秒流控限制）。建议采用三层合并优先级（后者覆盖前者）：

1. **基础层（自动）**：QuestDB `ctp_instrument` 同步全市场合约基础参数（`margin_rate` 缺失时回退默认 `0.1`，`fee` 默认 `0`）：
   ```sql
   SELECT symbol, exchange_id, product_id, volume_multiple, price_tick,
          long_margin_ratio, short_margin_ratio, expire_date, is_trading
   FROM ctp_instrument
   LATEST ON ts PARTITION BY symbol
   WHERE is_trading = true;
   ```
2. **品种覆盖层（配置）**：在本地 `market.json` 中增加按品种配置的 `product_overrides`（一次覆盖该品种所有月份，如 `IM2606` / `IM2701` / `IM2703`）：
   ```json
   {
     "product_overrides": {
       "IM": { "margin_rate": 0.12, "open_fee": 0, "close_fee": 0, "close_today_fee": 0 },
       "rb": { "margin_rate": 0.10, "open_fee": 2, "close_fee": 2, "close_today_fee": 2 }
     }
   }
   ```
3. **合约精确覆盖层（配置 / 可选定时查）**：`market.json` 的 `instruments` 精确覆盖单合约，或按需对“当前有持仓/自选的活跃合约”低频查一次 `QryInstrumentMarginRate`。

### 3.5 `paperctp` 侧的解耦改造

- **剥离 `self.config` 对 `instruments` 的强绑定**：状态文件哈希只绑定不可变账务规则（如 `mark_on_roll`、`replay` 配置），不再因每日新挂牌合约（如 `IM2703`）而拒绝加载旧 `paper.sqlite`。
- **支持运行时热更新合约表**：提供内部方法 `exchange.upsert_instruments(items)` 及受 `--control-token` 保护的运维同步入口（或内置定时从 QuestDB 拉取），新合约上线无需重启服务、不丢历史持仓与净值曲线。

---

## 4. 期货实时行情接入设计

### 4.1 两条渐进路径与 QuestDB 实测基准

#### 路径 1（一阶段首选，零改动 `watcher`）：直接从 QuestDB 拉取行情
直接复用已有 `aiohttp.ClientSession` 请求 QuestDB HTTP `/exec` 接口，无需新增任何第三方驱动，且周末/盘后可自动加载最近收盘盘口。

在 `192.168.5.18:9000`（6,079 万行 `ctp_tick`、880 个合约）上的实测基准：

| 查询方式 | 实测耗时 | 结论 |
| --- | --- | --- |
| 全表无条件 `LATEST ON ts PARTITION BY symbol` | `245.6 ms` | 扫描全部历史分区，会随表增长变慢，**禁止用于循环轮询** |
| 限定当日分区 `WHERE ts >= '<当日零点>' LATEST ON ts PARTITION BY symbol` | **`42.5 ms`** | 一次性拿到全市场 880 合约最新盘口，适合快照同步 |
| 尾部时间检查 `SELECT max(ts), max(insert_at) FROM ctp_tick WHERE ts >= ...` | **`2.7 ms`** | 仅命中当日分区尾部 |
| 实测入库延迟 `insert_at - ts` | **`~0.69 s`** | `db_writer` 1s/1000行批量 flush，叠加轮询后端到端延迟约 **1~2 秒** |

- **启动冷加载**：先拉一次最新收盘/当日快照（允许回溯最近交易日分区）联合 `ctp_daily` 的涨跌停价，使周末/盘后启动也能立刻获得全市场盘口：
  ```sql
  WITH latest_tick AS (
      SELECT symbol, trading_day, last_price, bid_price1, bid_volume1, ask_price1, ask_volume1, ts, insert_at
      FROM ctp_tick
      WHERE ts >= dateadd('d', -5, now())
      LATEST ON ts PARTITION BY symbol
  ),
  latest_daily AS (
      SELECT symbol, exchange_id, lower_limit_price, upper_limit_price, pre_settlement_price
      FROM ctp_daily
      LATEST ON ts PARTITION BY symbol
  )
  SELECT t.symbol, t.trading_day, d.exchange_id,
         t.bid_price1, t.ask_price1, t.last_price,
         d.lower_limit_price, d.upper_limit_price,
         t.bid_volume1, t.ask_volume1, t.ts, t.insert_at
  FROM latest_tick t
  LEFT JOIN latest_daily d ON t.symbol = d.symbol;
  ```
- **盘中混合拉取策略（兼顾吞吐与撮合不漏触价）**：
  1. **全市场盯市快照（每 1~2 秒）**：对当日分区执行增量查询，**必须带 `ts` 分区裁剪**（`WHERE ts >= dateadd('m', -2, now()) AND insert_at > :last_insert_at`，严禁不带 `ts` 条件的 `WHERE insert_at > ...` 全表扫描），用于无活跃挂单合约的盯市和深度查询。
  2. **有活跃挂单/条件单的少数合约（逐笔补拉）**：针对 `exchange.active_orders` 中存在的少数合约，单独执行 `WHERE symbol IN (...) AND ts > :symbol_last_ts ORDER BY ts ASC`，逐笔回放每一条 500ms Tick 给撮合器（`< 5 ms`），避免 1 秒快照轮询漏掉盘中瞬时触价后回弹的成交机会。
- **自动日切**：当同步器观察到最新 `trading_day > paperctp.day` 时，自动调用 `DAY <trading_day>` 推进交易日并触发日结归档。
- **适用边界**：
  - ✅ 手工下单、中低频/波段/日内策略仿真、WebUI 实时净值/持仓/VaR 盯市、周末/盘后测试；
  - ❌ 500ms 级高频抢盘口/微结构做市测试（需要切换到下方路径 2）。

#### 路径 2（后续低延迟增强）：`watcher/collector.lua` 旁路直推
- 若后续需要测试毫秒级抢单/盘口撮合，在 `watcher/collector.lua` 收到 `on_tick` 时增加一路非阻塞 TCP/UDP 旁路推送给本机 `127.0.0.1:18614`，跳过 QuestDB 1s flush 批量缓冲，延迟压至 `< 5ms`。

### 4.2 接入实时行情前 `paperctp` 必须完成的 3 项底层改造

1. **`TICK` 持久化节流（防 SQLite IO 打爆）**：
   - 将 `TICK` 移出每笔必写盘的 `MUTATING` 路径：行情先纯内存更新 `quotes`/`marks` 并执行撮合；
   - **仅当该 `TICK` 实际触发了成交、条件单激活或账户净值点写入**时立即落盘，纯盘口刷新按定时节流（例如每 10 秒或仅在退出时落盘一次最新盘口）。
2. **支持实盘单边空盘口（实测 22% 合约触发）**：
   - 实测当前 880 个合约最新快照中，有 **193 个 `bid_price1 IS NULL`（22%）**、**182 个 `ask_price1 IS NULL`（21%）**，均为冷门远月无挂单或涨跌停封板，`last_price` 全部非空、`bid > ask` 为 0。
   - 扩展 `Quote` 允许 `bid` 或 `ask` 单边缺省（对应侧 `volume=0` 且不参与对侧撮合，仍正常使用 `last` 盯市），并在集合竞价/停牌期间过滤非法字段而不整条拒收。
3. **兼容 `ctp_daily` 5 分钟刷新窗口的涨跌停软边界**：
   - `ctp_tick` 不含涨跌停价，而 `watcher/db_writer.lua` 每 5 分钟才 flush 一次 `ctp_daily`（`DAILY_INTERVAL_MS = 300000`），因此开盘头 5 分钟（`09:00–09:05`、`21:00–21:05`）`ctp_daily` 可能仍是上一交易日涨跌停或新合约暂缺。
   - 同步器与 `parse_quote` 对缺失或轻微滞后的 `lower`/`upper` 采用软兜底（缺失时临时按 `last ± 15%` 估算，若实盘 `last` 略超昨日涨跌停则自动扩宽边界，5 分钟后自动对齐当日真实涨跌停）。

---

## 5. 持仓风险指标（VaR / CVaR / 压力测试）设计

### 5.1 分层指标体系

#### 第一层：实时结构与极端风险（仅依赖当前盘口 + 合约表，立即可上线）
- **敞口与杠杆**：
  - 多头名义敞口 $\sum_{\text{long}} |M_i|$、空头名义敞口 $\sum_{\text{short}} |M_i|$、净敞口（Net）、总敞口（Gross），其中 $M_i = \text{mark}_i \times \text{volume}_i \times \text{multiplier}_i$
  - 实际杠杆倍数 = $\text{Gross Notional} / \text{Balance}$
  - 单品种集中度（Top-N 品种占总敞口比重）
- **涨跌停板极端压力测试（Limit-Move Stress Test）**：
  - 直接读取 `Quote.upper` / `Quote.lower`（来自 `ctp_daily`）：
  - 计算“全部多仓同时跌停、全部空仓同时涨停”的最坏情景损失 $\Delta P_{\text{limit}}$、情景后剩余权益、以及是否穿仓（`Balance + ΔP < 0` 或风险度 > 100%）。

#### 第二层：统计风险指标（VaR / CVaR / Component VaR）
- **期货品种风险因子映射（解决远月新合约历史短问题）**：
  - 将具体合约按 `product_id` 映射到品种主连/加权指数（例如 `IM2703` → `IM`，`rb2701` → `rb`）；
  - 同品种各月份持仓按带符号名义市值合并为风险因子敞口向量 $w = (w_1, \dots, w_K)^\top$；
  - 从 QuestDB `ctp_product_daily` 读取过去 $N$ 个交易日（默认 $N=250$，支持切换 `60 / 120 / 250`）的品种对数/简单日收益率矩阵 $R \in \mathbb{R}^{N \times K}$。
- **核心输出指标**：
  1. **历史模拟法 VaR（主口径，95% / 99%，1 日）**：
     - 计算历史 $N$ 天模拟组合盈亏 $L_t = \sum_{k=1}^K w_k r_{t,k}$；
     - 取 5% / 1% 分位亏损额及占当前动态权益百分比。
  2. **CVaR / Expected Shortfall（尾部期望损失，95%）**：
     - 取最差 5% 交易日的平均亏损额，弥补正态分布低估期货肥尾与跳空风险的缺陷。
  3. **参数法 VaR 与 Component VaR（风险贡献拆解）**：
     - 计算协方差矩阵 $\Sigma$（支持普通样本协方差及 EWMA $\lambda=0.94$），组合日波动率 $\sigma_p = \sqrt{w^\top \Sigma w}$；
     - 边际风险贡献 $\text{MCR}_k = \frac{(\Sigma w)_k}{\sigma_p}$，单品种风险贡献 $\text{CVaR}_k = z_\alpha \cdot w_k \cdot \text{MCR}_k$，满足 $\sum_k \text{CVaR}_k = \text{VaR}_{\text{param}}$；
     - 在 WebUI 持仓/风控面板中展示每个品种的**风险贡献占比（%）**以及多空组合的**分散化收益**（独立 VaR 之和 − 组合 VaR）。

### 5.2 品种历史日线库（`ctp_product_daily`）的冷启动与自给闭环

```sql
-- 品种主连/加权指数日线（用于 VaR 收益率矩阵）
CREATE TABLE IF NOT EXISTS ctp_product_daily (
    ts TIMESTAMP,                    -- 交易日零点
    product_id SYMBOL CAPACITY 256,
    exchange_id SYMBOL,
    dominant_symbol SYMBOL,          -- 当日主力合约代码（按持仓量/成交量最大）
    close_price DOUBLE,
    settlement_price DOUBLE,
    daily_return DOUBLE,             -- 已处理换月跳空的连续日收益率
    source SYMBOL                    -- 'backfill' | 'ctp_daily'
) TIMESTAMP(ts) PARTITION BY YEAR WAL
DEDUP UPSERT KEYS(ts, product_id);
```

- **冷启动（一次性）**：用独立离线脚本（数据源可选 AKShare / TqSdk / Tushare）回填过去 1~2 年全品种主连复权日收益率写入 `ctp_product_daily`。
- **日常自给（每日 15:45 收盘后）**：直接从你自己的 QuestDB `ctp_daily` 按各品种当日主力合约计算日收益率并追加写入 `ctp_product_daily`（换月日按同一新主力合约的 `close / pre_settlement - 1` 计算，天然无换月跳空！），此后 **100% 脱离外部免费爬虫源**。

---

## 6. 分阶段实施路线

| 阶段 | 状态 | 核心交付 | 依赖改动范围 |
| --- | --- | --- | --- |
| **Phase 1：合约自动持久化与热加载** | **已完成** | 1. QuestDB 建 `ctp_instrument` 表（含一次性冷启动脚本 `tools/seed_instruments_qdb.py`）；<br>2. `ctp.luajit/examples/watcher` 盘前自动写入全市场期货合约；<br>3. `paperctp` 解耦 `config` 哈希并支持启动/定时从 QuestDB 同步可交易合约 + 品种费率/保证金覆盖。 | `ctp.luajit/examples/watcher` + `paperctp/market.py`, `exchange.py`, `questdb.py` |
| **Phase 2：实时盘口同步与一期结构风控** | **进行中**（1–2 已完成，3 待开发） | 1. ✅ `paperctp` 完成 `TICK`/净值持久化节流、回滚保护 + 单边涨跌停盘口兼容；<br>2. ✅ 新增 QuestDB 实时/收盘盘口同步器（含自动日切）；<br>3. ⬜ WebUI 新增**敞口 / 实际杠杆 / 涨跌停板压力测试**卡片。 | `paperctp` 服务端 + WebUI |
| **Phase 3：历史日线与 VaR 风控引擎** | **待开发** | 1. QuestDB 建 `ctp_product_daily` 并完成历史 250 日冷启动回填 + 每日 `ctp_daily` 自动汇总任务；<br>2. `paperctp` 增加风控模块（历史模拟 VaR / CVaR + 参数法 Component VaR）；<br>3. WebUI 增加风险分析面板与单品种风险贡献列。 | 离线同步脚本 + `paperctp/risk.py` + WebUI |
