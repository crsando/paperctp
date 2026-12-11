# paperctp

`paperctp` 为 `ctp.luajit` 提供自建模拟交易前置。模拟环境使用独立构建的 Trader 兼容库，沿用现有的 `libctpc`、Lua 接口和行情库。模拟库使用本项目的 TCP 协议，连接 IPv4 回环地址。

`ctp.luajit` 通过 `dlopen` 按 `ctp_ver` 动态加载对应的 Trader/MD 库，无需复制一套运行时目录。把模拟库安装到 `<CTPC_LIBDIR>/providers/paperctp/`（或通过 `CTPC_PROVIDER_PAPERCTP` 指定）后，只需在账号配置或 `new_trader(server)` 中填写 `ctp_ver = "paperctp-6.7.13"`（或简写 `"paperctp"`）即可与实盘账号并存切换。

## 模拟交易与本地行情

本地服务默认绑定 `127.0.0.1:18614`。以下命令加载一份合成盘口和初始持仓。

```sh
python3 paper_server.py --market demo_market.json
```

- 查询阶段接通了合约列表、投资者持仓和柜台深度快照。合约支持全量和精确查询，结果带有期货产品类别、交易所、最小价位和乘数。无合约或持仓记录时返回空结果，未配置深度快照时返回查询错误。
- 交易阶段支持按行情逐 tick 续撮合、异步委托和成交回报、冻结与撤单。委托、成交、持仓和资金以 `(broker, user)` 为账户键，登录同一账户后可以继续查询和撤单。

| CTP 方法 | Lua trader 模板入口 | 行为 |
| --- | --- | --- |
| `ReqQryInstrument` | `query_instrument([symbol])` | 以 `InstrumentID`、`ExchangeID`、`ExchangeInstID`、`ProductID` 过滤 |
| `ReqQryInvestorPosition` | `query_position()` | 以合约、交易所过滤，返回多空、今昨仓量和冻结量 |
| `ReqQryDepthMarketData` | `query_depth_market_data(symbol)` | 返回买卖一价格及剩余量、最新价、涨跌停和快照时间 |
| `ReqOrderInsert` / `ReqOrderAction` | `place`、`trade`、`cancel` | 限价 GFD、最新价触发的条件限价 GFD、限价或一档市价 IOC/FOK、最新价 IOC/FOK、撤单、`OnRtnOrder` 和 `OnRtnTrade` |
| `ReqQryOrder` / `ReqQryTrade` | `query_order([symbol])` / `query_trade([symbol])` | 以合约、交易所、委托或成交编号、时间段过滤，保留原交易日和委托会话号 |
| `ReqQryTradingAccount` | `query_account()` | 权益、可用资金、占用和冻结保证金、当日手续费、平仓盈亏和浮动盈亏 |

模拟配置使用 `tcp://127.0.0.1:18614`，`broker` 可用 `9999`，账号和终端认证字段使用模拟值。认证、登录和结算确认使用本地流程。多行查询使用 CTP 的最后一行标记结束，空结果使用空字段回调。服务端和模拟 Trader 使用同一版内部协议，更新时一起替换。

### 快照与撮合规则

- `--market` 读取本地 JSON。`instruments` 通过 `exchange`、`product`、`tick`、`multiplier` 扩充或覆盖默认目录。默认合约为 `rb2701`、`cu2701`、`IF2701`、`IH2701`、`IC2701` 和 `IM2701`。`quotes` 提供初始盘口，字段与下方 `TICK` 相同。`positions` 可按 `symbol` 和 `side`（`long` 或 `short`）配置每个新账户的 `today`、`yesterday` 和可选成本价 `price`。
- 所有账户共用一份外部买卖一档。报单和每次 `TICK` 都会尝试撮合，先处理买单，再处理卖单。每侧先处理可成交的市价 IOC，随后按买价从高到低或卖价从低到高，同价按进入撮合队列的顺序。按对手一档价成交，每笔成交扣减该侧数量。新 tick 用完整快照替换该合约盘口，盘口剩余量可以再次补充。未完结的 GFD 保持原优先级，同一委托可跨多个 tick 成交。
- 报单检查价格步长、已知涨跌停、数量和类型。日内涨跌停改变时，已挂单只有在其限价重新落入涨跌停范围内才参与撮合。有效的限价 GFD 可在无报价时挂起。`examples/trade.lua` 通过查询盘口定价，遇到无报价会在报单前返回错误。
- IOC/AV 立即撮合可成交部分，撤销余量。IOC/CV 是 FOK，需要同一档足量才成交。`AnyPrice` 市价 IOC 直接取当时对手价，`LastPrice` IOC 用当时最新价作限价，仍按对手一档价成交。原 Lua `order_insert` 零价分支使用 `LastPrice` IOC。两种零价类型均要求已有报价。原七字段 `INSERT`（含请求 ID）仍默认限价 GFD，追加三个字段可指定 `OrderPriceType`、`TimeCondition`、`VolumeCondition`，使用 CTP 字符值。
- 条件限价 GFD 支持最新价与触发价的 `>`、`>=`、`<`、`<=` 比较，对应 CTP `ContingentCondition` 的 `5` 至 `8`。用原始 `req("OrderInsert", fields)` 提供 `StopPrice`，或在追加三字段的文本 `INSERT` 后再追加 `ContingentCondition` 和 `StopPrice`。提交时冻结资金或仓位。当前报价或后续 tick 满足条件时，把委托排到当时同价队列尾部。未触发委托可撤销，或随当日 GFD 一起到期。
- 开仓计入今仓。平仓冻结反向可平仓位，实际成交扣仓，撤单或到期释放余量。SHFE/INE 普通平仓和平昨使用昨仓，平今使用今仓。其他交易所普通平仓先昨后今，查询合并同合约同方向。当前模型包含单合约投机委托和一档外部流动性。多档深度、模拟委托互撮、真实排队、其他触发条件、多腿单、套保和强平尚未实现。

### 实时推送、逐 tick 回放与交易日

`TICK`、`DAY`、`STEP` 在回环端口上可由任何完成 `HELLO` 的本地测试进程发送。请求以 Tab 分隔并以换行结尾。每个行情事件处理完毕后，同账户的已结算会话会收到对应的异步交易回报。

```text
TICK <id> <YYYYMMDD> <symbol> <bid> <ask> <last> <lower> <upper> <bid_volume> <ask_volume> <HH:MM:SS>
DAY <id> <YYYYMMDD>
STEP <id>
```

- `TICK` 只接受当前交易日、已知合约、合法报价和非负整数盘口量。输入顺序决定撮合顺序，时间字段用于回报和查询过滤。允许夜盘时间跨过自然日。
- `--replay ticks.jsonl` 从文件加载事件。每次 `STEP` 处理一条，返回游标、当前交易日和 `OK` 或 `EOF`。可在每次推进之间报单、撤单、查询。以 `TICK` 开始且未配置 `trading_day` 时，首个 tick 决定初始交易日。其他情况下使用 `--market` 的 `trading_day`，缺省时使用启动时的 UTC 日期。
- `DAY` 或回放中的 `DAY` 事件将交易日推进到更大的有效日期，撤销尚未完成的 GFD，先释放冻结再归档上一日，合并今昨仓为昨仓，并清除可成交的旧盘口。旧最新价继续作为盯市参考，直到新 tick 到达。交易日由事件驱动，交易所假期和夜盘日历由回放数据提供。

以下示例的 JSONL 文件依次包含两个 tick 和一次日切。

```jsonl
{"type":"TICK","trading_day":"20270104","symbol":"rb2701","bid":3500,"ask":3501,"last":3500,"lower":3300,"upper":3700,"bid_volume":4,"ask_volume":1,"time":"09:30:01"}
{"type":"TICK","trading_day":"20270104","symbol":"rb2701","bid":3499,"ask":3500,"last":3500,"lower":3300,"upper":3700,"bid_volume":4,"ask_volume":2,"time":"09:30:02"}
{"type":"DAY","trading_day":"20270105"}
```

```sh
python3 paper_server.py --market demo_market.json --replay ticks.jsonl --state paper.sqlite
printf 'HELLO\nSTEP\t1\n' | nc -w 1 127.0.0.1 18614
printf 'HELLO\nTICK\t2\t20270104\trb2701\t3500\t3501\t3500\t3300\t3700\t4\t2\t09:30:03\n' | nc -w 1 127.0.0.1 18614
```

### 账户、资金和日结

- `(broker, user)` 有独立的订单、成交、持仓、冻结和资金账簿。该账户的连接共享订单引用空间，登录的 `MaxOrderRef` 返回已受理的最大引用。重连后通过查询恢复状态，在线会话接收新回报。
- `--state paper.sqlite` 在 SQLite 事务内保存账户账簿、交易日、行情剩余量、回放游标及单号。提交后发送回报。重启时使用相同的行情配置、回放文件和状态路径。每个状态文件供一个服务实例使用。省略 `--state` 时状态在同一进程内跨连接共享。
- `accounting.starting_cash` 默认每账户 `1000000.00` 元。各合约可配置 `margin_rate`（默认 `0.1`，范围 `0` 至 `1`）、`open_fee`、`close_fee` 和 `close_today_fee`（元/手）。费用默认零，省略 `close_today_fee` 时沿用 `close_fee`。普通平仓按实际使用的今昨仓桶计费。初始持仓成本默认取初始最新价，首次获得报价的未定价仓以该报价定成本，并从当时起计入保证金和盈亏。
- 保证金按持仓桶加权成本 × 乘数 × 手数 × 保证金率占用。开仓挂单按限价冻结保证金和手续费。有报价的限价卖开用当时的涨停价估算冻结，零价 IOC 用对手价估算。成交按实际成交价产生持仓保证金并扣费，撤销释放未成交部分，平仓释放对应占用。成交前复核开仓资金和仓位上限，复核失败则撤掉该委托的剩余量。允许平仓释放风险。
- 多仓盈亏为（标记价或平仓价 − 成本）× 乘数 × 手数，空仓反向。权益等于现金加浮盈亏，可用等于权益扣占用保证金、冻结保证金和冻结手续费。默认 `accounting.mark_on_roll=true`，日切将浮盈亏划入现金，并以最近最新价重设成本。设为 `false` 可一直沿用持仓成本。费用和平仓盈亏的当日累计在日切归档后归零。
- 文本协议在 `HELLO 2` 下扩展 `ACCOUNT` 字段，依序为权益、可用、占用保证金、冻结保证金、当日手续费、当日平仓盈亏、浮盈亏、冻结手续费、上日权益。结算后可用 `SETTLEMENTS <id> [YYYYMMDD]` 查询日结，返回交易日、同一组金额和实际划入现金的盯市盈亏。日结以撤单释放后的账簿为准，金额查询显示两位小数。历史日结目前通过文本协议提供。

## 构建与部署模拟 Trader

在 macOS arm64 上以仓库自带的 CTP 6.7.13 头文件构建并验证。以下命令从本目录执行。

```sh
make -C compat
client_lib=../ctp.luajit/build/ctp-6.7.13-macos
paper_trader=compat/build/thosttraderapi_se.framework
python3 check_compat.py --libdir "$client_lib" --trader "$paper_trader"
make -C compat install LIBDIR="$client_lib"
```

`check_compat.py` 使用临时 HOME、独立 flow 目录、随机回环端口、`CTPC_PROVIDER_PAPERCTP` 和 `demo_market.json`。验收包括未改动的 `examples/trade.lua` 的开仓预演、模拟平昨成交和缺行情失败，以及异步逐 tick 成交、条件单、IOC、账户重连、资金查询和跨日 CTP 回报。

安装到 `<LIBDIR>/providers/paperctp/`（或设置 `CTPC_PROVIDER_PAPERCTP`）后，在 `~/.ctp.luajit/accounts.lua` 的 `trader` 账号配置中设置 `ctp_ver = "paperctp-6.7.13"`（或简写 `"paperctp"`），交易前置配置为 `tcp://127.0.0.1:18614`。建议使用独立的 `CTPC_FLOW_DIR`（绝对路径且目录已存在）。模拟 Trader 只接受本机回环地址。切回实盘时只需选择未设置 `ctp_ver`（或设为 `"ctp-6.7.13"` / `"ctp"`）的实盘账号。

Linux x86-64 上执行 `make -C compat linux`（安装执行 `make -C compat install LIBDIR=...`），产物为 `compat/build/libthosttraderapi_se.so`，`--libdir` 指向该机器现有 CTP 6.7.10 构建或安装目录。Linux 头文件已通过语法检查。Linux 原生链接和运行尚待验证。

## 原厂协议探针

以下记录来自使用官方 Trader 库的早期协议验证。

- macOS arm64，CTP 6.7.13。用 `ctp.luajit` 现有构建产物实测，production 和 evaluation 都能向本机发起握手，并把本机返回的 `9001` 错误交给 Lua 的 `OnRspError`。
- 握手请求为 `0x3025`，响应为 `0x3026`。`wire.py` 支持 TCP 拆包、XMP 帧、已观察到的 FTD 交易头、零游程解码以及字段长度检查。服务只记录交易号和字段长度。
- Linux x86-64，CTP 6.7.10。静态检查确认该 SDK 也有前置握手及 RSA 验证路径，尚未执行 Linux SDK 联调。

### 继续做成功握手的前提

macOS SDK 在 `OnRspApiHandshake` 处理前置回包时，对 `FrontHandshakeData` 使用内置信任的 RSA 公钥验证，成功后发起 `ReqVerifyApiKey`。`OnRspVerifyApiKey` 的成功分支才调用 `OnFrontConnected`。当前 SDK 公开头文件里未找到注册自签名测试前置信任的接口。Linux 6.7.10 静态检查中也观察到了对应的前置验证。复用官方库跑完整本地前置，需要 SDK 信任的授权测试签名端或厂商提供的自建兼容前置接口。

`9001` 是本项目定义的握手拒绝码，用来验证回包由官方 SDK 解析并送给应用。当前尚未打通 `OnFrontConnected`、认证、登录、结算确认、报单或撤单。

## 运行

从本目录运行协议测试和 macOS 集成测试。

```sh
python3 -m unittest -v
python3 check_ctpc.py
```

集成测试需要 `luajit`、`luv` 和相邻的 `ctp.luajit` 项目，默认使用其 `build/ctp-6.7.13-macos` 已有产物，可用 `--libdir` 指定其他构建目录。测试自动打开回环端口，为每次运行隔离 SDK 会话文件。通过时，两种模式均显示收到 `OnRspError 9001`。SDK 还会打印 `Unsupported API`，对应它收到的非零握手错误码。

单独启动观察服务时，默认监听 `127.0.0.1:18613`。

```sh
python3 paperctp.py
```

单独验证 SDK 时，可在另一终端运行原生探针。

```sh
make
./ctp_trader_probe tcp://127.0.0.1:18613 --timeout 2
make clean
```

macOS 可追加 `--evaluation`。当前前置会触发 `OnRspError`，探针以状态码 1 退出，表示未观察到 `OnFrontConnected`。探针只允许连接 `127.0.0.1`。

协议参考：[JR/T 0016—2014《期货交易数据交换协议》](https://raw.githubusercontent.com/openctp/openctp/master/docs/%E6%9C%9F%E8%B4%A7%E4%BA%A4%E6%98%93%E6%95%B0%E6%8D%AE%E4%BA%A4%E6%8D%A2%E5%8D%8F%E8%AE%AE.pdf)。编解码以实际 SDK 本地观测为准。
