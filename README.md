# paperctp

`paperctp` 为 `ctp.luajit` 提供按 CTP 版本号 ABI 兼容的模拟交易前置，专注服务于交易下单、撤单、查询、资金/持仓与日结的全链路测试（不包含行情 MD 模拟）。

模拟 Trader 动态库实现与官方 `CThostFtdcTraderApi` 相同的二进制接口，内部使用简洁的明文 Tab TCP 协议与服务端通信，支持连接本机或局域网内的 `tcp://<host>:<port>`。

## 目录结构

```text
paperctp/          模拟交易所核心（market.py、exchange.py、questdb.py、server.py、ctl.py、log.py、web.py、static/）
compat/            ABI 兼容的 C++ Trader 动态库与纯虚桩生成器（gen_autostub.py）
deploy/            systemd 用户服务模板（paperctp.service）
fixtures/          示例行情与初始持仓配置（demo_market.json）
tools/             QuestDB 合约元信息冷启动工具（dump_instruments.lua、seed_instruments_qdb.py）
tests/             Python 单元测试、运维测试与 ctp.luajit 端到端验收
probe/             早期原厂 CTP 协议（XMP/FTDC）探针归档
pyproject.toml     uv 项目配置与 CLI 入口（paperctp / paperctp-ctl）
Makefile           统一构建、安装与测试入口
```

## 与 `ctp.luajit` 的搭配与安装布局

`ctp.luajit` 在编译期固定一套 CTP SDK 版本（macOS `6.7.13` / Linux `6.7.10`），运行时通过账号里的 `provider` 字段按 `dlopen` 动态切换底层 Trader 实现，业务代码、模板与 `libctpc` 均无需修改：

- **定位分工**：`paperctp` 只负责按编译期固定的 CTP 版本兼容 Trader API，通过 `compat/tools/gen_autostub.py` 从 `ctp.luajit/lib/<CTP_VER>/ThostFtdcTraderApi.h` 自动生成虚表桩，确保与同版本 `libctpc` 的 ABI 严格对齐。
- **开发目录与安装目录分离**：
  - **开发目录**（`ctp.luajit/build/<CTP_VER>/` 与 `paperctp/compat/build/`）：仅用于本地开发与 `make test`，互不拷贝产物，测试时通过 `CTPC_LIBDIR` 和 `CTPC_PROVIDER_PAPERCTP` 显式指向构建目录。
  - **系统安装目录**（默认 `PREFIX=/usr/local`）：
    ```text
    /usr/local/lib/ctp.luajit/
    ├── libctpc.dylib (Linux: libctpc.so)
    ├── cdefs.lua
    └── provider/
        ├── ctp/             # ctp.luajit 安装：官方 md / trader 动态库
        └── paperctp/        # paperctp 安装：模拟 trader 动态库（不含 md）
    ```
    > `paperctp` 只提供 Trader 库，因此 `accounts.lua` 中仅 `trader` 配置 `provider = "paperctp"`，`collector` 保持默认（`provider = "ctp"`）。以后若升级 `ctp.luajit` 编译所用的 CTP SDK 版本，记得同步重新编译并安装 `paperctp`。
- **Provider 查找顺序**（由 `ctp.luajit/lua/ctp/init.lua` 决定）：
  1. 环境变量 `CTPC_PROVIDER_<PROVIDER>`（如 `CTPC_PROVIDER_PAPERCTP`，用于开发/测试单次覆盖）；
  2. `<LIBDIR>/provider/<provider>/`（标准安装路径，如 `/usr/local/lib/ctp.luajit/provider/paperctp/`）。
- **账号配置示例**（`~/.ctp.luajit/accounts.lua`）：

```lua
return {
    trader = {
        paper = {
            front_addr = "tcp://192.168.5.10:18614", -- 或本机 tcp://127.0.0.1:18614
            broker = "9999",
            user = "paper",
            pass = "paper",
            app_id = "paper",
            auth_code = "0000000000000000",
            production = false,
            provider = "paperctp", -- 实盘为 "ctp"（默认可省略）
        },
    },
}
```

建议使用独立的 `CTPC_FLOW_DIR`。切回实盘时只需切换到未设置 `provider`（或设为 `"ctp"`）的实盘账号。

## 快速启动（uv）

项目由 `uv` 管理 Python 运行环境（仅依赖轻量异步库 `aiohttp` 提供可选只读 WebUI），服务端默认仅监听本机回环 `127.0.0.1:18614`（局域网暴露时显式传入 `--host 0.0.0.0` 并建议同时配置 `--control-token` / `PAPERCTP_CONTROL_TOKEN`）：

```sh
uv sync
uv run paperctp --market fixtures/demo_market.json --web-port 18615
# 如需直接接入 QuestDB 中的全市场合约（ctp_instrument）与实时/最新行情（ctp_tick / ctp_daily）：
uv run paperctp --market fixtures/demo_market.json --questdb http://192.168.5.18:9000 --web-port 18615
```

开启 `--questdb <URL>`（或环境变量 `PAPERCTP_QUESTDB_URL`，不可与 `--replay` 同时启用）后，服务端启动时会从 QuestDB 冷加载 `ctp_instrument` 全市场可交易期货合约（自动跳过 `is_trading = false`）、`ctp_daily` 涨跌停板与 `ctp_tick` 最新盘口（支持缺一侧报价的涨跌停/冷门单边盘口，并立即持久化初始快照），随后在后台按 `--questdb-interval`（默认 `1.0s`）增量轮询：对存在活跃挂单/条件单的合约逐笔回放撮合，对其余合约拉取按 `ts` 分区裁剪的最新快照（纯盯市净值采样默认 15s 节流），同时按 `--questdb-instrument-interval`（默认 `300s`）刷新合约与涨跌停板并支持交易日自动日切。日常由 `ctp.luajit/examples/watcher` 在盘前自动写入 `ctp_instrument`，冷启动或手工补录也可使用 `uv run python tools/seed_instruments_qdb.py --profile simnow-7x24 --questdb http://192.168.5.18:9000`。

开启 `--web-port 18615` 后，浏览器访问 `http://127.0.0.1:18615/` 即可打开只读监控界面：通过顶部账户选择框切换任意系统已登记账户（无需客户端当前在线），查看账户余额与风险度、历史资金净值曲线（持久化到 SQLite `account_history`，支持数据库侧等距降采样）、当前今昨仓持仓，以及当日委托、当日成交、当前盘口与历史日结 Tab（支持 `--web-host` 单独指定监听地址）。只读 HTTP API 提供 `/api/snapshot`（支持 `?quotes=0` 轻量轮询）、`/api/quotes`（支持 `?q=` 筛选与 `?limit=` 限流）、`/api/accounts/{broker}/{user}/activity` 与 `/api/accounts/{broker}/{user}/history`。也支持 `uv run python -m paperctp ...`。调研背景与 CTP 语义演进见 [docs/ctp-research-roadmap.md](docs/ctp-research-roadmap.md)，后续实时行情、全市场合约同步与持仓风险指标（VaR）规划见 [docs/market-data-and-risk.md](docs/market-data-and-risk.md)。

### 已接通的 CTP 交易接口

| CTP 方法 | Lua trader 模板入口 | 行为 |
| --- | --- | --- |
| `SubscribePrivateTopic` | `start()`（`libctpc` 默认 `RESTART`） | 支持 `RESTART` / `RESUME`（登录后重放当日委托与成交再衔接实时推送）与 `QUICK`（仅推送登录后回报）；无本地流文件时 `RESUME` 等价于 `RESTART` |
| `ReqAuthenticate` / `ReqUserLogin` / `ReqSettlementInfoConfirm` | `start()` | 本地模拟认证、登录、结算确认，返回 `TradingDay`、`FrontID`、`SessionID` 与当日 `MaxOrderRef`；支持多地址回退（含 `localhost` 双栈）与同实例断线自动重连 |
| `ReqQryInstrument` | `query_instrument([symbol])` | 按 `InstrumentID`、`ExchangeID`、`ExchangeInstID`、`ProductID` 过滤，返回期货品种、乘数、最小变动价位 |
| `ReqQryInvestorPosition` | `query_position()` | 按合约、交易所过滤，返回多空、今昨仓量、冻结量以及 `PositionCost`、`OpenCost`、`UseMargin`、`PositionProfit` |
| `ReqQryDepthMarketData` | `query_depth_market_data(symbol)` | 返回买卖一价格及剩余量、最新价、涨跌停和快照时间；无盘口返回错误 |
| `ReqOrderInsert` / `ReqOrderAction` | `place`、`trade`、`cancel` | 限价 GFD、最新价触发的条件限价 GFD、限价或一档市价 IOC/FOK、最新价 IOC/FOK；两阶段 `OnRtnOrder`（先 `InsertSubmitted`/`Unknown`/空 `OrderSysID`，再 `Accepted`/分配 `OrderSysID`）、`OnRtnTrade`、按 `FrontID+SessionID+OrderRef` 或 `ExchangeID+OrderSysID` 校验撤单，拒单回调回填请求结构体 |
| `ReqQryOrder` / `ReqQryTrade` | `query_order([symbol])` / `query_trade([symbol])` | 返回当前交易日委托/成交，支持合约、交易所、编号与时间段过滤 |
| `ReqQryTradingAccount` | `query_account()` | 权益、可用资金、占用和冻结保证金、当日手续费、平仓盈亏、浮动盈亏、冻结手续费和上日权益 |

服务端和模拟 Trader 始终使用同一版内部协议（当前为 v3），更新时一起替换。

### 快照、撮合与账务规则

- **行情与初始配置（`--market`）**：读取本地 JSON。`instruments` 通过 `exchange`、`product`、`tick`、`multiplier`、`margin_rate`（默认 `0.1`）、`open_fee`、`close_fee`、`close_today_fee` 扩充或覆盖默认合约（且优先级高于 QuestDB 动态同步）；可选 `product_overrides` 按品种覆盖 QuestDB 同步合约的手续费或保证金率；`quotes` 提供初始盘口（支持单边缺失报价 `bid: null` 或 `ask: null`）；`positions` 可按 `symbol`、`side`（`long`/`short`）、`today`、`yesterday` 和可选 `price` 配置每个新账户的初始持仓（无初始盘口时必须显式提供 `price`）；可选 `accounts` 列表（`broker`、`user` 及可选 `starting_cash`）在启动时预登记账户；`accounting.starting_cash` 默认 `1000000.00`，`accounting.mark_on_roll` 默认 `true`。以 `DAY` 事件开头的回放必须显式提供 `trading_day`。
- **撮合规则**：完全忽略盘口交易量（不检查也不扣减 `bid_volume`/`ask_volume`）。立即限价单在资金/仓位及涨跌停校验通过后直接按指定限价全量成交；市价单（`AnyPrice`）按最新对手价（买按 `ask`、卖按 `bid`，单边缺价时自动回退最新价 `last`）全量成交；最新价单（`LastPrice`）按 `last` 全量成交；条件限价单在 `last` 触发后按指定限价全量成交。所有报单业务校验统一在服务端完成，非法报单通过 `OnRspOrderInsert` 返回明确错误码及原始请求字段；在途队列超限时客户端返回 `-2`。
- **报单类型**：
  - 限价单（立即单校验通过即按指定价全量成交，不依赖盘口深度，支持 GFD / IOC / FOK）；
  - `AnyPrice`（市价单，按最新 `ask`/`bid` 成交，缺对手价回退 `last`）与 `LastPrice`（按最新价 `last` 成交，对应 Lua `order_insert` 零价分支），均要求已有行情快照；
  - 条件限价 GFD（支持最新价 `>`/`>=`/`<`/`<=` 触发价，对应 `ContingentCondition` 的 `5`–`8`，提交即冻结并挂起待触发，可查询与撤单，触发后按指定价全量成交）。
- **仓位与保证金**：开仓计入今仓；平仓冻结反向可平仓位。SHFE/INE 普通平仓和平昨用昨仓、平今用今仓；其他交易所普通平仓先昨后今。保证金按持仓加权成本 × 乘数 × 手数 × 保证金率占用；日切（`DAY`）撤销所有未完结 GFD、按盯市或成本结转、合并今昨仓为昨仓、归档日结并清空当日委托/成交表（`MaxOrderRef` 按日归零，与真实 CTP 当日查询语义一致）。回放模式下若存在待消费的回放事件，会拒绝与之冲突的手工 `DAY` 日切。
- **持久化（`--state`）**：使用 SQLite WAL 模式单事务持久化账户账簿、交易日、引用到的动态合约、盘口、回放游标及单号，一个状态文件仅供单个服务实例独占。**注意**：状态文件仅与账务参数、初始持仓/账户及 `--replay` 哈希绑定，QuestDB 合约与盘口动态更新不会导致状态文件失效；仅修改账务/回放配置或升级快照格式时才需更换或清理旧状态文件。

## 监控、控制命令与日志

### 协议控制命令与 `paperctp-ctl`

完成 `HELLO` 的连接可发送只读监控命令 `STATUS`；写操作（`TICK`、`DAY`、`STEP`、`DEPOSIT`、`WITHDRAW`、`RESET`）在服务端设置了 `--control-token` / `PAPERCTP_CONTROL_TOKEN` 时需先发送 `CTL <id> <token>` 鉴权（Tab 分隔、换行结尾）：

```text
CTL <id> <token>
STATUS <id>
TICK <id> <YYYYMMDD> <symbol> <bid> <ask> <last> <lower> <upper> <bid_volume> <ask_volume> <HH:MM:SS>
DAY <id> <YYYYMMDD>
STEP <id>
DEPOSIT <id> <broker> <user> <amount>
WITHDRAW <id> <broker> <user> <amount>
RESET <id> <broker> <user> [amount]
```

- `STATUS`：只读监控命令（不写盘、不改状态），依次返回 `trading_day`、`uptime_sec`、`clients`、`accounts`、`active_orders`、`orders`、`trades`、`quotes`、`replay_cursor`、`replay_total`、`revision`。
- `TICK` / `DAY` / `STEP`：注入盘口快照、推进交易日、或按 `--replay ticks.jsonl` 逐条回放。
- `DEPOSIT` / `WITHDRAW` / `RESET`：对已存在账户进行资金入金、出金（不可超过可用资金）或资金重置（仅调整目标总权益，保留现有持仓与挂单，目标金额不可低于当前占用与冻结保证金/手续费；不传 `amount` 时重置回该账户默认初始资金），同步调整 `pre_balance` 避免污染当日盈亏并写入 `account_history`。

推荐使用内置 CLI `paperctp-ctl`（默认连接 `127.0.0.1:18614`，支持 `--host` / `--port` / `--timeout` / `--token`）：

```sh
uv run paperctp-ctl ping                                # 本机存活探针
uv run paperctp-ctl --host 192.168.5.10 ping            # 局域网存活探针
uv run paperctp-ctl --host 192.168.5.10 status          # key=value 运行指标
uv run paperctp-ctl --host 192.168.5.10 status --json   # JSON 指标，便于脚本/看板采集
uv run paperctp-ctl --host 192.168.5.10 --token "$TOKEN" day 20270105                 # 推进交易日
uv run paperctp-ctl --host 192.168.5.10 --token "$TOKEN" step                         # 推进一条回放事件
uv run paperctp-ctl --host 192.168.5.10 --token "$TOKEN" deposit 9999 paper 500000    # 账户入金
uv run paperctp-ctl --host 192.168.5.10 --token "$TOKEN" withdraw 9999 paper 100000   # 账户出金
uv run paperctp-ctl --host 192.168.5.10 --token "$TOKEN" reset 9999 paper 10000000    # 重置账户资金（保留持仓与挂单）
```

### 日志与优雅退出

- 日志写往 `stderr`，风格与 `ctp.luajit` / `service.lua` 一致，支持环境变量或 CLI 参数：
  - `PAPERCTP_LOG_LEVEL` / `--log-level`：`debug` / `info` / `warn` / `error` / `off`（默认 `info`）
  - `PAPERCTP_LOG_FORMAT` / `--log-format`：`auto` / `text` / `journal`（默认 `auto`）
- `auto` 模式下自动检测 `JOURNAL_STREAM`：接入 `journald` 时输出 syslog 优先级前缀（`<7>`/`<6>`/`<4>`/`<3>`）并省略重复时间戳，支持 `journalctl -p warning` 等按级别过滤；交互终端下输出带毫秒时间戳的纯文本。
- 收到 `SIGTERM` 或 `SIGINT` 时优雅退出：停止监听、主动关闭所有活跃客户端连接、关闭 SQLite WAL 连接，并以状态码 `0` 退出。

## Linux 服务器部署（`systemd --user`）

适用于局域网 Linux 服务器（如 `thinklab` / `192.168.5.10`，已开启 `loginctl enable-linger`）：

### 首次部署

```sh
git clone git@github.com:crsando/paperctp.git ~/src/paperctp
cd ~/src/paperctp
uv sync
# 如该主机同时运行 ctp.luajit 客户端，再构建模拟 Trader 兼容库（需同级目录存在 ../ctp.luajit/lib）：
# make build

mkdir -p ~/.config/systemd/user
cp deploy/paperctp.service ~/.config/systemd/user/paperctp.service
# 建议在 unit 中配置 Environment=PAPERCTP_CONTROL_TOKEN=<随机口令>
systemctl --user daemon-reload
systemctl --user enable --now paperctp.service
```

服务单元默认监听 `0.0.0.0:18614`（交易协议）和 `0.0.0.0:18615`（只读 WebUI，局域网访问 `http://192.168.5.10:18615/`），直接接入 QuestDB (`http://192.168.5.18:9000`) 同步全市场合约与实时盘口，账户默认空仓 100 万起步，状态保存在 `~/.local/share/paperctp/paper.sqlite`。

### 日常更新与运维

```sh
# 更新代码并重启服务
cd ~/src/paperctp
git pull --ff-only
uv sync
# 仅在同时需要本机 Trader 兼容库时执行：make build
cp deploy/paperctp.service ~/.config/systemd/user/paperctp.service
systemctl --user daemon-reload
systemctl --user restart paperctp.service

# 查看服务状态与实时日志
systemctl --user status paperctp
journalctl --user -u paperctp -f
journalctl --user -u paperctp -p warning

# 远程查询运行指标（任意局域网机器）
uv run paperctp-ctl --host 192.168.5.10 status --json
```

> 如修改了 `--market` 配置文件，重启前需先停止服务并删除旧的 `~/.local/share/paperctp/paper.sqlite*`。

## 构建、安装与测试

在根目录执行：

```sh
make sync           # 初始化/同步 uv 虚拟环境
make                # 构建当前平台的 compat 模拟 Trader 动态库（支持 DEBUG=1 SANITIZE=1）
make test           # 运行 Python 单元测试、当前平台 C++ 语法检查和 ctp.luajit 联调验收
make test-py        # 仅运行 Python 单元与运维测试
make test-compat    # 运行 ctp.luajit 端到端验收（使用开发构建目录）
make syntax-all     # 同时检查 macOS 与 Linux 两套 SDK 头文件的 C++ 语法
sudo make install   # 安装到 /usr/local/lib/ctp.luajit/provider/paperctp/（支持 PREFIX / DESTDIR）
sudo make uninstall # 卸载已安装的 provider/paperctp 目录
make clean          # 清理构建产物
```

- macOS arm64：构建产物在 `compat/build/thosttraderapi_se.framework`，安装至 `/usr/local/lib/ctp.luajit/provider/paperctp/thosttraderapi_se.framework`（CTP 6.7.13 ABI）。
- Linux x86-64：构建产物在 `compat/build/libthosttraderapi_se.so`，安装至 `/usr/local/lib/ctp.luajit/provider/paperctp/libthosttraderapi_se.so`（CTP 6.7.10 ABI）。

## 原厂协议探针（归档）

早期针对官方 Trader SDK 原生 XMP/FTDC 握手的验证代码已归档在 [probe/](probe/) 目录。如需单独运行：

```sh
make test-probe
uv run python probe/check_ctpc.py

# 单独运行 C++ 探针需先启动协议监听端（预期收到 OnRspError error_id=9001，探针按未建连退出码 1 返回）
uv run python probe/paperctp.py --port 18613 &
make -C probe && ./probe/ctp_trader_probe tcp://127.0.0.1:18613 --timeout 2
```

协议参考：[JR/T 0016—2014《期货交易数据交换协议》](https://raw.githubusercontent.com/openctp/openctp/master/docs/%E6%9C%9F%E8%B4%A7%E4%BA%A4%E6%98%93%E6%95%B0%E6%8D%AE%E4%BA%A4%E6%8D%A2%E5%8D%8F%E8%AE%AE.pdf)。
