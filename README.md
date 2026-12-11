# paperctp

`paperctp` 为 `ctp.luajit` 提供按 CTP 版本号 ABI 兼容的模拟交易前置，主要用于交易下单、撤单、查询、资金/持仓与日结测试。模拟库使用本项目的 TCP 协议，支持连接本机或局域网内的 `tcp://<host>:<port>`。

`ctp.luajit` 通过 `dlopen` 按 `ctp_ver` 动态加载对应的 Trader 库，无需复制运行时目录。把模拟库安装到 `<CTPC_LIBDIR>/providers/paperctp/`（或通过 `CTPC_PROVIDER_PAPERCTP` / `CTPC_PROVIDER_DIR` 指定）后，只需在账号配置或 `new_trader(server)` 中填写 `ctp_ver = "paperctp-6.7.13"`（Linux 为 `"paperctp-6.7.10"`，或简写 `"paperctp"`）即可与实盘账号并存切换。

## 目录结构

```text
paperctp/          模拟交易所核心（market.py、exchange.py、server.py、ctl.py、log.py）
compat/            ABI 兼容的 C++ Trader 动态库与纯虚桩生成器
deploy/            systemd 用户服务模板（paperctp.service）
fixtures/          本地示例行情与初始持仓配置（demo_market.json）
tests/             Python 单元测试与 ctp.luajit 端到端集成验收
probe/             早期原厂 CTP 协议（XMP/FTDC）探针归档
pyproject.toml     uv 项目配置与 CLI 入口（paperctp / paperctp-ctl）
Makefile           统一构建、安装与测试入口
```

## 快速启动（uv）

项目由 `uv` 管理 Python 运行环境（零第三方运行时依赖），服务端默认监听 `0.0.0.0:18614`（可用 `--host` / `--port` 指定）：

```sh
uv sync
uv run paperctp --market fixtures/demo_market.json
```

也支持 `uv run python -m paperctp ...`。

- 查询阶段接通了合约列表、投资者持仓和柜台深度快照。合约支持全量和精确查询，结果带有期货产品类别、交易所、最小价位和乘数。无合约或持仓记录时返回空结果，未配置深度快照时返回查询错误。
- 交易阶段支持按行情逐 tick 续撮合、异步委托和成交回报、冻结与撤单。委托、成交、持仓和资金以 `(broker, user)` 为账户键，同交易日内重连后可继续查询和撤单。

| CTP 方法 | Lua trader 模板入口 | 行为 |
| --- | --- | --- |
| `ReqQryInstrument` | `query_instrument([symbol])` | 以 `InstrumentID`、`ExchangeID`、`ExchangeInstID`、`ProductID` 过滤 |
| `ReqQryInvestorPosition` | `query_position()` | 以合约、交易所过滤，返回多空、今昨仓量和冻结量 |
| `ReqQryDepthMarketData` | `query_depth_market_data(symbol)` | 返回买卖一价格及剩余量、最新价、涨跌停和快照时间 |
| `ReqOrderInsert` / `ReqOrderAction` | `place`、`trade`、`cancel` | 限价 GFD、最新价触发的条件限价 GFD、限价或一档市价 IOC/FOK、最新价 IOC/FOK、撤单、`OnRtnOrder` 和 `OnRtnTrade` |
| `ReqQryOrder` / `ReqQryTrade` | `query_order([symbol])` / `query_trade([symbol])` | 返回当前交易日委托/成交，支持合约、交易所、编号与时间段过滤 |
| `ReqQryTradingAccount` | `query_account()` | 权益、可用资金、占用和冻结保证金、当日手续费、平仓盈亏和浮动盈亏 |

模拟配置使用 `tcp://<host>:18614`（例如 `tcp://127.0.0.1:18614` 或局域网服务器 `tcp://192.168.5.10:18614`），`broker` 可用 `9999`，账号和终端认证字段使用模拟值。认证、登录和结算确认使用本地流程。多行查询使用 CTP 的最后一行标记结束，空结果使用空字段回调。服务端和模拟 Trader 使用同一版内部协议，更新时一起替换。

### 快照与撮合规则

- `--market` 读取本地 JSON。`instruments` 通过 `exchange`、`product`、`tick`、`multiplier` 扩充或覆盖默认目录。默认合约为 `rb2701`、`cu2701`、`IF2701`、`IH2701`、`IC2701` 和 `IM2701`。`quotes` 提供初始盘口，字段与下方 `TICK` 相同。`positions` 可按 `symbol` 和 `side`（`long` 或 `short`）配置每个新账户的 `today`、`yesterday` 和可选成本价 `price`。
- 所有账户共用一份外部买卖一档。报单和每次 `TICK` 都会尝试撮合，先处理买单，再处理卖单。每侧先处理可成交的市价 IOC，随后按买价从高到低或卖价从低到高，同价按进入撮合队列的顺序。按对手一档价成交，每笔成交扣减该侧数量。新 tick 用完整快照替换该合约盘口，盘口剩余量可以再次补充。未完结的 GFD 保持原优先级，同一委托可跨多个 tick 成交。
- 报单检查价格步长、已知涨跌停、数量和类型，所有业务校验统一在服务端完成并通过 `OnRspOrderInsert` 返回明确错误码。日内涨跌停改变时，已挂单只有在其限价重新落入涨跌停范围内才参与撮合。有效的限价 GFD 可在无报价时挂起。`examples/trade.lua` 通过查询盘口定价，遇到无报价会在报单前返回错误。
- IOC/AV 立即撮合可成交部分，撤销余量。IOC/CV 是 FOK，需要同一档足量才成交。`AnyPrice` 市价 IOC 直接取当时对手价，`LastPrice` IOC 用当时最新价作限价，仍按对手一档价成交。原 Lua `order_insert` 零价分支使用 `LastPrice` IOC。两种零价类型均要求已有报价。原七字段 `INSERT`（含请求 ID）默认限价 GFD，追加字段可指定 `OrderPriceType`、`TimeCondition`、`VolumeCondition`、`ContingentCondition` 和 `StopPrice`，使用 CTP 字符值。
- 条件限价 GFD 支持最新价与触发价的 `>`、`>=`、`<`、`<=` 比较，对应 CTP `ContingentCondition` 的 `5` 至 `8`。提交时冻结资金或仓位；当前报价或后续 tick 满足条件时，把委托排到当时同价队列尾部。未触发委托可撤销，或随当日 GFD 一起到期。
- 开仓计入今仓。平仓冻结反向可平仓位，实际成交扣仓，撤单或到期释放余量。SHFE/INE 普通平仓和平昨使用昨仓，平今使用今仓。其他交易所普通平仓先昨后今，查询合并同合约同方向。当前模型包含单合约投机委托和一档外部流动性。多档深度、模拟委托互撮、真实排队、其他触发条件、多腿单、套保和强平尚未实现。

### 实时推送、逐 tick 回放与控制命令

`STATUS`、`TICK`、`DAY`、`STEP` 在回环端口上可由任何完成 `HELLO` 的本地进程发送。请求以 Tab 分隔并以换行结尾。每个行情事件处理完毕后，同账户的已结算会话会收到对应的异步交易回报。

```text
STATUS <id>
TICK <id> <YYYYMMDD> <symbol> <bid> <ask> <last> <lower> <upper> <bid_volume> <ask_volume> <HH:MM:SS>
DAY <id> <YYYYMMDD>
STEP <id>
```

- `STATUS` 为只读监控命令（不写盘、不改变状态），依次返回：`trading_day`、`uptime_sec`、`clients`、`accounts`、`active_orders`、`orders`、`trades`、`quotes`、`replay_cursor`、`replay_total`、`revision`。
- `TICK` 只接受当前交易日、已知合约、合法报价和非负整数盘口量。输入顺序决定撮合顺序，时间字段用于回报和查询过滤。允许夜盘时间跨过自然日。
- `--replay ticks.jsonl` 从文件加载事件。每次 `STEP` 处理一条，返回游标、当前交易日和 `OK` 或 `EOF`。可在每次推进之间报单、撤单、查询。以 `TICK` 开始且未配置 `trading_day` 时，首个 tick 决定初始交易日。其他情况下使用 `--market` 的 `trading_day`，缺省时使用启动时的 UTC 日期。
- `DAY` 或回放中的 `DAY` 事件将交易日推进到更大的有效日期：撤销尚未完成的 GFD，先释放冻结再归档结算数据，合并今昨仓为昨仓，清空当日委托/成交表（`MaxOrderRef` 按日归零，与真实 CTP 当日查询语义一致），并清除可成交的旧盘口。旧最新价继续作为盯市参考，直到新 tick 到达。

内置控制与监控 CLI `paperctp-ctl`（默认连接 `127.0.0.1:18614`，可用 `--host` / `--port` 指定远端服务器）：

```sh
uv run paperctp-ctl ping                            # 存活探针（HELLO -> OK）
uv run paperctp-ctl --host 192.168.5.10 status      # 输出 key=value 运行指标
uv run paperctp-ctl status --json                   # 输出 JSON 指标，便于脚本/监控采集
uv run paperctp-ctl day 20270105                    # 推进交易日
uv run paperctp-ctl step                            # 推进一条回放事件
```

### 账户、资金和日结

- `(broker, user)` 有独立的订单、成交、持仓、冻结和资金账簿。同交易日内该账户的连接共享订单引用空间，登录的 `MaxOrderRef` 返回当日已受理的最大引用。重连后通过查询恢复状态，在线会话接收新回报。
- `--state paper.sqlite` 使用 WAL 模式在 SQLite 事务内保存账户账簿、交易日、行情剩余量、回放游标及单号，提交后发送回报。重启时使用相同的行情配置、回放文件和状态路径。每个状态文件供一个服务实例使用。省略 `--state` 时状态在同一进程内跨连接共享。
- `accounting.starting_cash` 默认每账户 `1000000.00` 元。各合约可配置 `margin_rate`（默认 `0.1`，范围 `0` 至 `1`）、`open_fee`、`close_fee` 和 `close_today_fee`（元/手）。费用默认零，省略 `close_today_fee` 时沿用 `close_fee`。普通平仓按实际使用的今昨仓桶计费。初始持仓成本默认取初始最新价，首次获得报价的未定价仓以该报价定成本，并从当时起计入保证金和盈亏。
- 保证金按持仓桶加权成本 × 乘数 × 手数 × 保证金率占用。开仓挂单按限价冻结保证金和手续费。有报价的限价卖开用当时的涨停价估算冻结，零价 IOC 用对手价估算。成交按实际成交价产生持仓保证金并扣费，撤销释放未成交部分，平仓释放对应占用。成交前复核开仓资金和仓位上限，复核失败则撤掉该委托的剩余量。允许平仓释放风险。
- 多仓盈亏为（标记价或平仓价 − 成本）× 乘数 × 手数，空仓反向。权益等于现金加浮盈亏，可用等于权益扣占用保证金、冻结保证金和冻结手续费。默认 `accounting.mark_on_roll=true`，日切将浮盈亏划入现金，并以最近最新价重设成本。设为 `false` 可一直沿用持仓成本。费用和平仓盈亏的当日累计在日切归档后归零。
- `ACCOUNT` 返回权益、可用、占用保证金、冻结保证金、当日手续费、当日平仓盈亏、浮盈亏、冻结手续费和上日权益。结算后可用 `SETTLEMENTS <id> [YYYYMMDD]` 查询历史日结，返回交易日、同一组金额和实际划入现金的盯市盈亏。

## 日志、优雅退出与 systemd 部署

### 日志与退出机制

- 日志写往 `stderr`，支持环境变量或命令行参数配置（风格与 `ctp.luajit` / `service.lua` 一致）：
  - `PAPERCTP_LOG_LEVEL` / `--log-level`：`debug` / `info` / `warn` / `error` / `off`（默认 `info`）
  - `PAPERCTP_LOG_FORMAT` / `--log-format`：`auto` / `text` / `journal`（默认 `auto`）
- `auto` 模式下会自动检测 `JOURNAL_STREAM`：在 `systemd`/`journald` 下自动输出 syslog 优先级前缀（`<7>`/`<6>`/`<4>`/`<3>`）并省略重复时间戳，可直接用 `journalctl -p warning` 等按级别过滤；在交互终端下输出带毫秒时间戳的纯文本。
- 收到 `SIGTERM` 或 `SIGINT` 时会优雅停机：停止接受新连接、关闭所有已连接客户端、提交并关闭 SQLite WAL 连接，并以退出码 `0` 退出。

### Linux 服务器（`systemd --user`）部署

适用于已开启 `loginctl enable-linger` 的用户级常驻部署（如克隆到 `~/src/paperctp`）：

```sh
git clone <repo-url> ~/src/paperctp
cd ~/src/paperctp
uv sync
make build

mkdir -p ~/.config/systemd/user
cp deploy/paperctp.service ~/.config/systemd/user/paperctp.service
systemctl --user daemon-reload
systemctl --user enable --now paperctp.service
```

常用运维与监控命令：

```sh
systemctl --user status paperctp
journalctl --user -u paperctp -f
journalctl --user -u paperctp -p warning
~/.local/bin/uv run --project ~/src/paperctp --no-sync paperctp-ctl status --json
```

其他局域网机器可直接连接该服务器的 `tcp://<服务器IP>:18614`（例如 `tcp://192.168.5.10:18614`），监控 CLI 也可直接查询：

```sh
uv run paperctp-ctl --host 192.168.5.10 status --json
```

## 构建、安装与测试

在根目录执行：

```sh
make sync       # 初始化/同步 uv 虚拟环境
make            # 构建 compat 模拟 Trader 动态库（支持 DEBUG=1 SANITIZE=1）
make test       # 运行 Python 单元测试、macOS/Linux C++ 语法检查和 ctp.luajit 联调验收
make install    # 安装到 ../ctp.luajit/build/.../providers/paperctp/
make clean      # 清理构建产物
```

安装到 `<LIBDIR>/providers/paperctp/`（或设置 `CTPC_PROVIDER_PAPERCTP` / `CTPC_PROVIDER_DIR`）后，在 `~/.ctp.luajit/accounts.lua` 的 `trader` 账号配置中设置 `ctp_ver = "paperctp-6.7.13"`（Linux 为 `"paperctp-6.7.10"`，或简写 `"paperctp"`），交易前置配置为 `tcp://127.0.0.1:18614`。建议使用独立的 `CTPC_FLOW_DIR`。

## 原厂协议探针（归档）

早期针对官方 Trader SDK 原生 XMP/FTDC 握手的验证代码已归档在 [probe/](probe/) 目录。如需单独运行探针测试：

```sh
make test-probe
uv run python probe/check_ctpc.py
make -C probe && ./probe/ctp_trader_probe tcp://127.0.0.1:18613 --timeout 2
```

协议参考：[JR/T 0016—2014《期货交易数据交换协议》](https://raw.githubusercontent.com/openctp/openctp/master/docs/%E6%9C%9F%E8%B4%A7%E4%BA%A4%E6%98%93%E6%95%B0%E6%8D%AE%E4%BA%A4%E6%8D%A2%E5%8D%8F%E8%AE%AE.pdf)。
