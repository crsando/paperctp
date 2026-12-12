# paperctp CTP 开发调研与演进罗盘

> 基线版本：`ab8ea95` · 更新日期：2026-12-12  
> 结合 [REVIEW.md](../REVIEW.md) 的代码审阅结论、OpenCTP / vn.py / WonderTrader 的主流工程实践，以及配套客户端 `ctp.luajit`（`order_book.lua` / `templates/trader.lua`）的真实状态机，本文作为 `paperctp` 持续对齐实盘 CTP 语义的设计罗盘。

---

## 1. 行业调研结论与横向对照

### 1.1 OpenCTP 生态与架构定位

- **服务端 vs 兼容层**：OpenCTP 的 7×24 模拟柜台核心（TTS，内存计算 + 状态重演 + 热备）闭源提供托管环境与二进制 SDK；而其开源的 `ctp2XTP`、`ctp2STP`（`ctp2tora`）、`ctp2EMT`、`ctp2OST` 等柜台适配层，以及 `openctp-ctp-channels` 多通道切换方案，与 `paperctp/compat` 采用**完全一致的 ABI 替换架构**。
- **可复用的工程范式**：
  1. ABI 严格对齐：通过头文件自动生成虚表桩（`paperctp` 已由 `compat/tools/gen_autostub.py` 实现）。
  2. 双向 ID 映射：完整维护 `(FrontID, SessionID, OrderRef)` 与 `(ExchangeID, OrderSysID)` 两组委托身份。
  3. 私有流重传语义：支持 `THOST_TERT_RESTART` / `THOST_TERT_QUICK`（`RESUME` 在无本地流文件时降级为等幂重传或明确说明边界）。

### 1.2 vn.py (`vnpy_ctp`)、WonderTrader (`TraderCTP`) 与 `ctp.luajit` 实践对照

| CTP 机制 | vn.py / WonderTrader 主流做法 | `ctp.luajit` 实际依赖 | `paperctp` 目标行为 |
| --- | --- | --- | --- |
| **两阶段 `OnRtnOrder`** | 先收 `InsertSubmitted('0')` + `Unknown('a')` + `OrderSysID=""`，再收 `Accepted('3')` + `NoTradeQueueing('3')` + `OrderSysID` | `order_book.lua` 显式区分 `"pending" -> "submitted" -> "working"`，并按 `OrderSysID` 非空建立 `by_sys` 索引 | **本期落地**：报单受理发出两阶段 `OnRtnOrder`（先 `InsertSubmitted/Unknown/""`，再 `Accepted/NoTradeQueueing(或NotTouched)/sysid`） |
| **委托双键与撤单** | 报单初期用 `FrontID+SessionID+OrderRef`，拿到 `OrderSysID` 后支持 `ExchangeID+OrderSysID` | `order_book.lua` 主键 `FrontID:SessionID:OrderRef`，副键 `ExchangeID:OrderSysID`；`order_cancel` 按此二选一发单 | **本期落地**：服务端按 `sysid` 存储、` (front_id, session_id, int(ref))` 唯一校验；`CANCEL` 严格校验两组标识 |
| **断线自动重连** | 依赖 CTP SDK 内置重连循环；`OnFrontDisconnected` 后等待下次 `OnFrontConnected` 重走登录链 | `templates/trader.lua` 明确假设“断线由 CTP 自动重连、libctpc 自动重走登录链” | **本期落地**：`trader.cpp` 实现多地址回退（修复 `localhost` 双栈）与可中断退避重连循环 |
| **拒单回调结构体** | `OnRspOrderInsert` / `OnRspOrderAction` 从非空 `pInputOrder` / `pInputOrderAction` 提取 `OrderRef` / `OrderSysID` | `order_book.lua` 在 `req_id` 之外也回退使用 `field.OrderRef` / `field.OrderSysID` | **本期落地**：`Pending` 缓存原始请求结构体，错误回调传回非空指针；`pending` 满时返回 `-2` |
| **私有流订阅** | `SubscribePrivateTopic(RESTART / QUICK)` | `libctpc` 默认调用 `SubscribePrivateTopic(THOST_TERT_RESTART)`；`order_book.lua` 做了 `TradeID` 去重以保证重传幂等 | **本期落地**：接通 `SubscribePrivateTopic`，`LOGIN` 透传模式，`RESTART`/`RESUME` 登录后按序重放当日 `ORDER`/`TRADE` |
| **持仓成本与盈亏** | 通过 `PositionCost / (Position * VolumeMultiple)`、`OpenCost`、`UseMargin`、`PositionProfit` 计算成本和敞口 | `order_rules.lua` 主要用 `Position`/`PositionDate`/`ShortFrozen`/`LongFrozen`；扩展策略需要成本与盈亏 | **本期落地**：`POSITIONS` 增补 `PositionCost`、`OpenCost`、`UseMargin`、`PositionProfit` |
| **`YdPosition` 静态快照** | 盘中平昨时 `YdPosition` 不递减，剩余昨仓按 `Position - TodayPosition` 计算 | `order_rules.lua` 按 `Position` 与 `PositionDate` 计算可用平昨，不直接依赖 `YdPosition` | **后续可选拟真**：保留清晰语义并在文档注明差异，后续可按需提供严格实盘拟真开关 |
| **非上期所 `OffsetFlag` 归一化** | DCE/CZCE/CFFEX/GFEX 成交回报统一返回 `Close('1')` | `order_rules.lua` 对非拆分交易所已统一发送 `Close('1')` | **后续可选拟真**：保持当前 `SPLIT_EXCHANGES = {"SHFE", "INE"}` 规则并文档化说明 |
| **查询流控 (`-2`/`-3`)** | 1 次/秒串行查询队列，遇 `-2`/`-3` 重试 | `templates/trader.lua` 已内置 1000ms 查询队列 | **本期基础对齐**：在途队列满返回 `-2`；模拟频控 `-3` 留作后续可选压测开关 |

---

## 2. 问题罗盘（合并审阅清单与落地计划）

| 编号 | 来源 | 优先级 | 问题摘要 | 本期状态 | 核心改动位置 |
| --- | --- | --- | --- | --- | --- |
| R1 | REVIEW #1 | 高 | 默认绑定 `0.0.0.0` 且控制指令无权限边界 | **本期修复** | `paperctp/server.py`, `paperctp/ctl.py`, `deploy/paperctp.service` |
| R2 | REVIEW #2 | 高 | IOC 开仓资金临界时仍扣未成交余量冻结金（含手续费）导致漏成交 | **本期修复** | `paperctp/exchange.py` |
| R3 | REVIEW #3 | 高 | 手工 `DAY` 日切与未消费回放冲突，导致游标卡死 | **本期修复** | `paperctp/exchange.py` |
| R4 | REVIEW #4 | 高 | 同一 Trader 实例断线后工作线程退出，无法自动重连 | **本期修复** | `compat/src/trader.cpp` |
| R5 | REVIEW #5 + 新发现 #3 | 高 | 撤单丢弃 `FrontID`/`SessionID`/`ExchangeID`；同账户多会话 `OrderRef` 全局撞号 | **本期修复** | `compat/src/trader.cpp`, `paperctp/server.py`, `paperctp/exchange.py` |
| N1 | 新发现 #1 | 高 | 非阻塞连接在 `EINPROGRESS` 时直接跳出 `addrinfo` 循环，`localhost`/双栈主机名连接失败 | **本期修复** | `compat/src/trader.cpp` |
| N2 | 调研核心项 | 高 | 实现真实 CTP 两阶段 `OnRtnOrder`（`InsertSubmitted/Unknown/""` → `Accepted/sysid`） | **本期实现** | `paperctp/exchange.py`, `paperctp/server.py`, `compat/src/trader.cpp` |
| R6 | REVIEW #6 | 中 | 初始持仓无 `price` 且无盘口时成本随登录时间漂移、首 tick 前零保证金 | **本期修复** | `paperctp/market.py`, `paperctp/exchange.py` |
| R7 | REVIEW #7 | 中 | 省略 `trading_day` 且首条回放为 `DAY` 时退回当前 UTC 日期导致历史回放启动失败 | **本期修复** | `paperctp/exchange.py` |
| R8 | REVIEW #8 | 中 | `SubscribePrivateTopic` 为空桩，忽略 `THOST_TERT_RESTART` 私有流重传 | **本期修复** | `compat/src/trader.cpp`, `paperctp/server.py` |
| N3 | 新发现 #2 | 中 | `OnRspOrderInsert` / `OnRspOrderAction` 传 `nullptr`，未回填请求结构体 | **本期修复** | `compat/src/trader.cpp` |
| N4 | 调研增强项 | 中 | `POSITIONS` 补齐 `PositionCost`、`OpenCost`、`UseMargin`、`PositionProfit` | **本期实现** | `paperctp/exchange.py`, `paperctp/server.py`, `compat/src/trader.cpp` |
| N5 | 新发现 #4 | 中 | `main()` 将运行期包在 `parser.error()` 中，吞掉运行期异常堆栈 | **本期修复** | `paperctp/server.py` |
| R9 | REVIEW #9 | 中 | 增量构建未跟踪 `DEBUG`/`SANITIZE`/`CTP_SDK` 参数变化 | **本期修复** | `compat/Makefile`, `probe/Makefile` |
| R10 | REVIEW #10 | 中 | Linux 默认 `make test` 执行 `-arch arm64` 导致 `g++` 失败 | **本期修复** | `compat/Makefile`, `Makefile` |
| L1-L4 | 低优汇总 | 低 | 补 `mark_on_roll=false` 跨日平仓测试、`ctl.py` `sendall`、慢连接关闭兜底、systemd 与探针文档补全 | **本期修复** | `tests/test_server.py`, `paperctp/ctl.py`, `paperctp/server.py`, `deploy/paperctp.service`, `README.md` |

---

## 3. 内部明文协议 v3 与两阶段 `OnRtnOrder` 约定

为同时承载两阶段报单回报、完整撤单标识、私有流订阅模式、持仓成本字段及控制面鉴权，客户端与服务端同步升级至协议版本 `3`：

1. **握手与控制鉴权**：
   - `HELLO\t3`（兼容无参数 `HELLO` 与 `HELLO\t2` 便于手工探测）→ `OK`
   - 若服务端配置了 `--control-token`（或环境变量 `PAPERCTP_CONTROL_TOKEN`），客户端在发送 `TICK` / `DAY` / `STEP` 前需先发送 `CTL\t<id>\t<token>` → `CTL\t<id>\tOK`；未鉴权调用返回错误码 `3`。
2. **登录与私有流订阅**：
   - `LOGIN\t<id>\t<broker>\t<user>[\t<private_mode>]`（`private_mode` 可选 `QUICK` / `RESTART` / `RESUME`，默认 `QUICK`）。
   - 返回 `LOGIN\t<id>\t<broker>\t<user>\t<day>\t<front_id>\t<session_id>\t<max_ref>`。
   - 当 `private_mode` 为 `RESTART` 或 `RESUME` 时，服务端在同一事务回包中紧跟 `LOGIN` 响应之后，按当日顺序推送所有已有委托（`ORDER\t\t...`）与成交（`TRADE\t...`），再无缝衔接实时推送。
3. **两阶段 `ORDER` 回报（21 个业务字段）**：
   - 在原 19 字段末尾追加 `front_id` 与 `submit_status`（`'0'`=`InsertSubmitted`，`'3'`=`Accepted`）。
   - `INSERT` 校验通过后：
     - **阶段 1（报单已提交）**：同步返回 `ORDER\t<req_id>\t...`，其中 `sysid=""`、`status="a"`（`Unknown`）、`submit_status="0"`（`InsertSubmitted`）；向同账户其他会话广播对应推送。
     - **阶段 2（交易所已接受）**：紧接着推送 `ORDER\t\t...`，其中 `sysid="<id>"`、`status="3"`（或条件单 `"b"`）、`submit_status="3"`（`Accepted`）。
     - **后续成交 / 撤单**：按撮合结果推送 `TRADE` 与 `ORDER`（`submit_status="3"`）。
4. **完整 `CANCEL` 标识**：
   - `CANCEL\t<id>\t<front_id>\t<session_id>\t<order_ref>\t<exchange_id>\t<order_sys_id>`
   - 支持两种合法组合：`ExchangeID + OrderSysID`（若同时带 `OrderRef` 则交叉校验一致），或 `FrontID + SessionID + OrderRef`（且若带 `ExchangeID` 须匹配）。
5. **持仓回报扩展（12 个业务字段）**：
   - `POSITIONS` 行在原 8 字段后追加 `position_cost`、`open_cost`、`use_margin`、`position_profit`（保留两位小数），映射到 `CThostFtdcInvestorPositionField` 对应字段。
6. **持久化快照版本**：
   - SQLite `paper_state` 快照升级为 `version: 2`（保存 `Order.front_id` / `Order.submit_status` 及 `Position.open_basis`），旧版快照启动时给出清晰的版本不兼容提示。
