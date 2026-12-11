-- Drive trading through the original ctp.luajit module and the replacement SDK.
local ctp = require "ctp"
local order_book = require "ctp.order_book"
local ffi = require "ffi"
local uv = require "luv"
ffi.cdef("int usleep(unsigned int);")

local port = tonumber(arg[1])
assert(port and port % 1 == 0 and port >= 1 and port <= 65535, "expected a TCP port")
local config = {
    front_addr = "tcp://127.0.0.1:" .. port,
    broker = "9999",
    user = "paper",
    pass = "paper",
    app_id = "paper",
    auth_code = "0000000000000000",
    production = false,
    ctp_ver = "paperctp-" .. ctp.abi_version,
}
local trader = ctp.new_trader(config)
assert(trader:start())

local function step(index, day)
    local socket = uv.new_tcp()
    local response = ""
    local done = false
    uv.tcp_connect(socket, "127.0.0.1", port, function(err)
        assert(not err, err)
        uv.write(socket, "HELLO\nSTEP\t90\n")
        uv.read_start(socket, function(read_error, data)
            assert(not read_error, read_error)
            if data then response = response .. data end
            if not data or response:match("^[^\n]*\n[^\n]*\n") then
                uv.close(socket)
                done = true
            end
        end)
    end)
    while not done do uv.run("once") end
    assert(response == "OK\nSTEP\t90\t" .. index .. "\t" .. day .. "\tOK\n", response)
end

local function wait_for(name, request_id, expected_error)
    local deadline = uv.hrtime() + 3000000000
    repeat
        local event = trader:recv(false)
        if event then
            local matches = event.func_name == name and (not request_id or event.req_id == request_id)
            local code = event.rsp_info and event.rsp_info.ErrorID or 0
            assert(code == (matches and expected_error or 0),
                event.func_name .. ": " .. (event.rsp_info and event.rsp_info.ErrorMsg or ""))
            assert(event.func_name ~= "OnFrontDisconnected", "paper front disconnected")
            if matches then return event end
        else
            ffi.C.usleep(10000)
        end
    until uv.hrtime() >= deadline
    error("timed out waiting for " .. name .. " in state " .. tostring(trader:state()))
end

local function query(name, filter)
    local req, err = trader:req(name, filter or {})
    assert(req > 0, err)
    local rows = {}
    repeat
        local event = wait_for("OnRsp" .. name, req)
        if event.field then rows[#rows + 1] = event.field end
        if event.is_last then return rows end
    until false
end

local ok, err = pcall(function ()
    wait_for("OnFrontConnected")
    wait_for("OnRspAuthenticate")
    local login = wait_for("OnRspUserLogin").field
    wait_for("OnRspSettlementInfoConfirm")
    assert(trader:is_ready() and login.SessionID > 0 and #login.TradingDay == 8)
    print("CTP login and settlement confirmed")

    local req, req_error = trader:req("QryTradingAccount", {})
    assert(req > 0, req_error)
    local account = wait_for("OnRspQryTradingAccount", req)
    assert(account.is_last and account.field.AccountID == "paper" and account.field.Available > 0)
    print("CTP paper account query returned funds")

    -- Server-side validation returns structured OnRspOrderInsert errors instead of -1.
    local bad_ref = assert(trader:next_order_ref())
    local bad_req = trader:req("OrderInsert", {
        InstrumentID = "rb2701", OrderRef = bad_ref, Direction = ctp.THOST_FTDC_D_Buy,
        CombOffsetFlag = "0", CombHedgeFlag = "1", VolumeTotalOriginal = 0,
        LimitPrice = 3500, OrderPriceType = ctp.THOST_FTDC_OPT_LimitPrice,
        TimeCondition = ctp.THOST_FTDC_TC_GFD, VolumeCondition = ctp.THOST_FTDC_VC_AV,
        ContingentCondition = ctp.THOST_FTDC_CC_Immediately,
    })
    assert(bad_req > 0)
    wait_for("OnRspOrderInsert", bad_req, 1)

    local book = order_book.new()
    book:on_login(login.FrontID, login.SessionID, login.TradingDay)
    local id = assert(trader:order_insert("rb2701", 3500, 1, "0"))
    local resting = wait_for("OnRtnOrder").field
    assert(resting.OrderRef == id.OrderRef and resting.OrderSysID ~= "")
    assert(resting.SessionID == login.SessionID and resting.FrontID == login.FrontID)
    assert(resting.OrderStatus == string.byte("3") and resting.VolumeTotalOriginal == 1)
    local order = assert(book:on_rtn_order(resting))
    assert(not order.terminal)

    local cancel, cancel_error = trader:order_cancel(resting)
    assert(cancel > 0, cancel_error)
    local canceled = wait_for("OnRtnOrder").field
    assert(canceled.OrderRef == resting.OrderRef and canceled.OrderSysID == resting.OrderSysID)
    assert(canceled.OrderStatus == string.byte("5") and canceled.VolumeTraded == 0)
    order = assert(book:on_rtn_order(canceled))
    assert(order.terminal and order.state == "canceled")
    print("CTP order rested, then canceled through the original order book")

    local catalog = query("QryInstrument")
    assert(#catalog > 2)
    local instrument = assert(query("QryInstrument", {InstrumentID = "rb2701"})[1])
    assert(instrument.ProductClass == ctp.THOST_FTDC_PC_Futures and instrument.PriceTick == 1)
    assert(instrument.ExchangeID == "SHFE" and instrument.VolumeMultiple == 10)
    assert(#query("QryInstrument", {InstrumentID = "missing"}) == 0)
    local depth = assert(query("QryDepthMarketData", {InstrumentID = "rb2701"})[1])
    assert(depth.BidPrice1 == 3500 and depth.AskPrice1 == 3501 and depth.AskVolume1 == 2)
    assert(depth.UpperLimitPrice == 3700 and depth.LowerLimitPrice == 3300 and depth.UpdateTime == "09:30:00")
    req = assert(trader:req("QryDepthMarketData", {InstrumentID = "cu2701"}))
    local missing = wait_for("OnRspQryDepthMarketData", req, 5)
    assert(missing.is_last and not missing.field and missing.rsp_info.ErrorMsg == "No market data configured")
    local positions = query("QryInvestorPosition")
    assert(#positions == 2 and #query("QryTrade") == 0)
    print("CTP contract catalog, positions, depth and missing-quote response confirmed")

    local function fill(symbol, price, volume, offset, expected_price, expected_volume, expected_status)
        local id = assert(trader:order_insert(symbol, price, volume, offset))
        local accepted = wait_for("OnRtnOrder").field
        assert(accepted.OrderRef == id.OrderRef and accepted.OrderStatus == string.byte("3"))
        assert(book:on_rtn_order(accepted))
        local trade = wait_for("OnRtnTrade").field
        assert(trade.OrderSysID == accepted.OrderSysID and trade.ExchangeID == accepted.ExchangeID)
        assert(trade.Volume == expected_volume and trade.Price == expected_price and #trade.TradeID > 0)
        assert(book:on_rtn_trade(trade))
        local updated = wait_for("OnRtnOrder").field
        assert(updated.OrderStatus == string.byte(expected_status) and updated.VolumeTraded == expected_volume)
        return updated
    end

    local partial = fill("rb2701", 3502, 3, "0", 3501, 2, "1")
    assert(partial.VolumeTotal == 1 and trader:order_cancel(partial) > 0)
    local canceled = wait_for("OnRtnOrder").field
    assert(canceled.OrderSysID == partial.OrderSysID and canceled.OrderStatus == string.byte("5"))
    assert(canceled.VolumeTraded == 2)
    local by_symbol = {InstrumentID = "rb2701"}
    positions = query("QryInvestorPosition", by_symbol)
    assert(#positions == 2 and positions[1].TodayPosition == 2 and positions[2].YdPosition == 2)
    fill("rb2701", 3499, -2, "3", 3500, 2, "0")
    positions = query("QryInvestorPosition", by_symbol)
    assert(#positions == 1 and positions[1].PositionDate == ctp.THOST_FTDC_PSD_History)
    assert(positions[1].PosiDirection == ctp.THOST_FTDC_PD_Long and positions[1].Position == 2)
    local orders, trades = query("QryOrder", by_symbol), query("QryTrade", by_symbol)
    assert(#orders == 3 and orders[2].OrderSysID == partial.OrderSysID and orders[2].VolumeTraded == 2)
    assert(orders[2].OrderStatus == string.byte("5") and orders[3].OrderStatus == string.byte("0"))
    assert(#trades == 2 and trades[1].OrderSysID == partial.OrderSysID and trades[2].Volume == 2)
    assert(trades[1].TradeID ~= trades[2].TradeID and trades[2].OffsetFlag == ctp.THOST_FTDC_OF_CloseToday)

    local close = fill("m2701", 2901, 3, "1", 2901, 2, "1")
    by_symbol = {InstrumentID = "m2701"}
    positions = query("QryInvestorPosition", by_symbol)
    assert(#positions == 1 and positions[1].Position == 1 and positions[1].LongFrozen == 1)
    local overclose = assert(trader:order_insert("m2701", 2901, 1, "3"))
    wait_for("OnRspOrderInsert", overclose.RequestID, 6)
    assert(trader:order_cancel(close) > 0)
    wait_for("OnRtnOrder")
    positions = query("QryInvestorPosition", by_symbol)
    assert(#positions == 1 and positions[1].Position == 1 and positions[1].LongFrozen == 0)
    print("CTP partial and full fills, close reservations, cancellation, and filtered order/trade queries confirmed")
    if arg[2] ~= "--replay" then return end

    local stop_ref = assert(trader:next_order_ref())
    local condition = ctp.THOST_FTDC_CC_LastPriceGreaterEqualStopPrice
    local stop_request = trader:req("OrderInsert", {
        InstrumentID = "IF2701", OrderRef = stop_ref, Direction = ctp.THOST_FTDC_D_Buy,
        CombOffsetFlag = "0", CombHedgeFlag = "1", VolumeTotalOriginal = 1,
        LimitPrice = 3900.4, StopPrice = 3900.4, VolumeCondition = ctp.THOST_FTDC_VC_AV,
        OrderPriceType = ctp.THOST_FTDC_OPT_LimitPrice, TimeCondition = ctp.THOST_FTDC_TC_GFD,
        ContingentCondition = condition,
    })
    assert(stop_request > 0)
    local stop = wait_for("OnRtnOrder").field
    assert(stop.OrderRef == stop_ref and stop.OrderStatus == string.byte("b"))
    assert(stop.StopPrice == 3900.4 and stop.ContingentCondition == condition)
    local index = assert(trader:order_insert("IF2701", 3900.4, 2, "0"))
    local pending = wait_for("OnRtnOrder").field
    assert(pending.OrderRef == index.OrderRef and pending.VolumeTraded == 0)
    local first_trade
    for tick, price in ipairs({3900.2, 3900.4}) do
        step(tick, login.TradingDay)
        if tick == 2 then
            local triggered = wait_for("OnRtnOrder").field
            assert(triggered.OrderRef == stop_ref and triggered.OrderStatus == string.byte("3"))
        end
        local trade = wait_for("OnRtnTrade").field
        local update = wait_for("OnRtnOrder").field
        assert(trade.OrderSysID == pending.OrderSysID and trade.Volume == 1 and trade.Price == price)
        assert(trade.TradingDay == login.TradingDay and trade.TradeID ~= first_trade)
        assert(update.OrderRef == index.OrderRef and update.VolumeTraded == tick)
        assert(update.OrderStatus == string.byte(tick == 1 and "1" or "0"))
        first_trade = trade.TradeID
    end
    assert(wait_for("OnRtnTrade").field.OrderRef == stop_ref)
    assert(wait_for("OnRtnOrder").field.OrderStatus == string.byte("0"))
    local marked = assert(query("QryTradingAccount")[1])
    assert(marked.CurrMargin > 0 and marked.FrozenMargin == 0 and marked.PositionProfit > 0)
    print("CTP received two asynchronous replay fills and a last-price trigger, then queried marked equity and margin")

    trader:stop()
    trader = ctp.new_trader(config)
    assert(trader:start())
    wait_for("OnFrontConnected")
    wait_for("OnRspAuthenticate")
    local reconnected = wait_for("OnRspUserLogin").field
    wait_for("OnRspSettlementInfoConfirm")
    assert(reconnected.SessionID ~= login.SessionID and tonumber(reconnected.MaxOrderRef) == tonumber(index.OrderRef))
    local filter = { InstrumentID = "IF2701" }
    local recovered = query("QryOrder", filter)
    assert(#recovered == 2 and recovered[1].StopPrice == 3900.4)
    local previous = recovered[2]
    assert(previous.SessionID == login.SessionID and previous.OrderRef == index.OrderRef and previous.VolumeTraded == 2)
    assert(#query("QryTrade", filter) == 3 and query("QryInvestorPosition", filter)[1].Position == 3)

    local ioc = assert(trader:order_insert("IF2701", 0, 2, "0"))
    assert(tonumber(ioc.OrderRef) > tonumber(index.OrderRef))
    local accepted = wait_for("OnRtnOrder").field
    assert(accepted.OrderPriceType == ctp.THOST_FTDC_OPT_LastPrice and accepted.TimeCondition == ctp.THOST_FTDC_TC_IOC)
    local trade = wait_for("OnRtnTrade").field
    assert(trade.OrderRef == ioc.OrderRef and trade.Volume == 1 and trade.Price == 3900.4)
    assert(wait_for("OnRtnOrder").field.OrderStatus == string.byte("1"))
    assert(wait_for("OnRtnOrder").field.OrderStatus == string.byte("2"))
    print("CTP reconnect recovered original session and history, and LastPrice IOC expired the unfilled lot")

    local gfd = assert(trader:order_insert("IF2701", 3900, 1, "0"))
    assert(wait_for("OnRtnOrder").field.OrderRef == gfd.OrderRef)
    local next_day = "20270105"
    step(3, next_day)
    local expired = wait_for("OnRtnOrder").field
    assert(expired.OrderRef == gfd.OrderRef and expired.OrderStatus == string.byte("5"))
    assert(expired.TradingDay == login.TradingDay)
    local settled = assert(query("QryTradingAccount")[1])
    assert(settled.TradingDay == next_day and settled.PositionProfit == 0 and settled.FrozenMargin == 0)
    assert(settled.PreBalance == settled.Balance)
    -- Day roll archives prior day orders and trades, matching real CTP intraday queries.
    assert(#query("QryOrder", filter) == 0 and #query("QryTrade", filter) == 0)
    step(4, next_day)
    local next_depth = assert(query("QryDepthMarketData", {InstrumentID = "rb2701"})[1])
    assert(next_depth.TradingDay == next_day)
    print("CTP received GFD expiry and queried the rolled account, current depth and clean new-day ledger")
end)
trader:stop()
assert(ok, err)
