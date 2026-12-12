-- Drive trading through the original ctp.luajit module and the replacement SDK.
local ctp = require "ctp"
local order_book = require "ctp.order_book"
local ffi = require "ffi"
local uv = require "luv"
ffi.cdef("int usleep(unsigned int);")

local port = tonumber(arg[1])
assert(port and port % 1 == 0 and port >= 1 and port <= 65535, "expected a TCP port")
local config = {
    -- Exercise dual-stack hostname resolution (localhost -> ::1 fallback to 127.0.0.1).
    front_addr = "tcp://localhost:" .. port,
    broker = "9999",
    user = "paper",
    pass = "paper",
    app_id = "paper",
    auth_code = "0000000000000000",
    production = false,
    provider = "paperctp",
}
local trader = ctp.new_trader(config)
assert(trader:start())

local function step(index, day)
    local socket = uv.new_tcp()
    local response = ""
    local done = false
    uv.tcp_connect(socket, "127.0.0.1", port, function(err)
        assert(not err, err)
        uv.write(socket, "HELLO\t3\nSTEP\t90\n")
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

local function wait_for(name, request_id, expected_error, allow_disconnect)
    local deadline = uv.hrtime() + 5000000000
    repeat
        local event = trader:recv(false)
        if event then
            local matches = event.func_name == name and (not request_id or event.req_id == request_id)
            local code = event.rsp_info and event.rsp_info.ErrorID or 0
            if event.func_name == "OnFrontDisconnected" then
                if matches then return event end
                assert(allow_disconnect, "paper front disconnected")
            else
                assert(code == (matches and expected_error or 0),
                    event.func_name .. ": " .. (event.rsp_info and event.rsp_info.ErrorMsg or ""))
                if matches then return event end
            end
        else
            ffi.C.usleep(10000)
        end
    until uv.hrtime() >= deadline
    error("timed out waiting for " .. name .. " in state " .. tostring(trader:state()))
end

local function wait_two_stage(book, expected_ref, expected_status)
    local submitted = wait_for("OnRtnOrder").field
    assert(submitted.OrderRef == expected_ref, "stage 1 OrderRef mismatch")
    assert(submitted.OrderSysID == "", "stage 1 OrderSysID must be empty")
    assert(submitted.OrderSubmitStatus == ctp.THOST_FTDC_OSS_InsertSubmitted, "stage 1 submit status")
    assert(submitted.OrderStatus == ctp.THOST_FTDC_OST_Unknown, "stage 1 order status")
    if book then
        local o = assert(book:on_rtn_order(submitted))
        assert(o.state == "submitted" and not o.terminal and not o.order_sys_id)
    end
    local accepted = wait_for("OnRtnOrder").field
    assert(accepted.OrderRef == expected_ref, "stage 2 OrderRef mismatch")
    assert(accepted.OrderSysID ~= "", "stage 2 OrderSysID must be assigned")
    assert(accepted.OrderSubmitStatus == ctp.THOST_FTDC_OSS_Accepted, "stage 2 submit status")
    assert(accepted.OrderStatus == string.byte(expected_status or "3"), "stage 2 order status")
    if book then
        local o = assert(book:on_rtn_order(accepted))
        assert(o.state == "working" and not o.terminal and o.order_sys_id == accepted.OrderSysID)
    end
    return submitted, accepted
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

if arg[2] == "--reconnect" then
    local ok, err = pcall(function ()
        wait_for("OnFrontConnected")
        wait_for("OnRspAuthenticate")
        local login1 = wait_for("OnRspUserLogin").field
        wait_for("OnRspSettlementInfoConfirm")
        assert(trader:is_ready())
        io.write("READY_FOR_RESTART\n")
        io.flush()
        -- Same trader instance must observe disconnect and automatically reconnect after server restart.
        wait_for("OnFrontDisconnected", nil, nil, true)
        wait_for("OnFrontConnected", nil, nil, true)
        wait_for("OnRspAuthenticate", nil, nil, true)
        local login2 = wait_for("OnRspUserLogin", nil, nil, true).field
        assert(login2.SessionID ~= login1.SessionID)
        -- Private stream RESTART replays existing day orders/trades before settlement confirm completes.
        local replayed_orders, replayed_trades = 0, 0
        local deadline = uv.hrtime() + 5000000000
        local settled = false
        while not settled and uv.hrtime() < deadline do
            local event = trader:recv(false)
            if event then
                if event.func_name == "OnRtnOrder" then
                    replayed_orders = replayed_orders + 1
                elseif event.func_name == "OnRtnTrade" then
                    replayed_trades = replayed_trades + 1
                elseif event.func_name == "OnRspSettlementInfoConfirm" then
                    assert(not event.rsp_info or event.rsp_info.ErrorID == 0)
                    settled = true
                end
            else
                ffi.C.usleep(10000)
            end
        end
        assert(settled and replayed_orders >= 1 and replayed_trades >= 1,
            string.format("expected RESTART replay (orders=%d trades=%d settled=%s)",
                replayed_orders, replayed_trades, tostring(settled)))
        assert(trader:is_ready())
        assert(#query("QryOrder") >= 1 and #query("QryTrade") >= 1)
        print("CTP same-instance auto-reconnect and RESTART private stream replay confirmed")
    end)
    trader:stop()
    assert(ok, err)
    os.exit(0)
end

local ok, err = pcall(function ()
    wait_for("OnFrontConnected")
    wait_for("OnRspAuthenticate")
    local login = wait_for("OnRspUserLogin").field
    wait_for("OnRspSettlementInfoConfirm")
    assert(trader:is_ready() and login.SessionID > 0 and #login.TradingDay == 8)
    print("CTP login and settlement confirmed over localhost dual-stack fallback")

    local req, req_error = trader:req("QryTradingAccount", {})
    assert(req > 0, req_error)
    local account = wait_for("OnRspQryTradingAccount", req)
    assert(account.is_last and account.field.AccountID == "paper" and account.field.Available > 0)
    print("CTP paper account query returned funds")

    -- Server-side validation returns structured OnRspOrderInsert errors with echoed InputOrder field.
    local bad_ref = assert(trader:next_order_ref())
    local bad_req = trader:req("OrderInsert", {
        InstrumentID = "rb2701", OrderRef = bad_ref, Direction = ctp.THOST_FTDC_D_Buy,
        CombOffsetFlag = "0", CombHedgeFlag = "1", VolumeTotalOriginal = 0,
        LimitPrice = 3500, OrderPriceType = ctp.THOST_FTDC_OPT_LimitPrice,
        TimeCondition = ctp.THOST_FTDC_TC_GFD, VolumeCondition = ctp.THOST_FTDC_VC_AV,
        ContingentCondition = ctp.THOST_FTDC_CC_Immediately,
    })
    assert(bad_req > 0)
    local bad_rsp = wait_for("OnRspOrderInsert", bad_req, 1)
    assert(bad_rsp.field and bad_rsp.field.OrderRef == bad_ref and bad_rsp.field.InstrumentID == "rb2701")

    local book = order_book.new()
    book:on_login(login.FrontID, login.SessionID, login.TradingDay)
    -- Place a conditional limit order so it stays working for cancel validation tests.
    local rest_ref = assert(trader:next_order_ref())
    local rest_req = assert(trader:req("OrderInsert", {
        InstrumentID = "rb2701", OrderRef = rest_ref, Direction = ctp.THOST_FTDC_D_Buy,
        CombOffsetFlag = "0", CombHedgeFlag = "1", VolumeTotalOriginal = 1,
        LimitPrice = 3500, StopPrice = 3600, OrderPriceType = ctp.THOST_FTDC_OPT_LimitPrice,
        TimeCondition = ctp.THOST_FTDC_TC_GFD, VolumeCondition = ctp.THOST_FTDC_VC_AV,
        ContingentCondition = ctp.THOST_FTDC_CC_LastPriceGreaterThanStopPrice,
    }))
    assert(rest_req > 0)
    local _, resting = wait_two_stage(book, rest_ref, "b")
    assert(resting.SessionID == login.SessionID and resting.FrontID == login.FrontID)
    assert(resting.VolumeTotalOriginal == 1)

    -- Mismatched SessionID or ExchangeID cancel must fail with echoed InputOrderAction field.
    local bad_cancel_req = assert(trader:req("OrderAction", {
        InstrumentID = "rb2701", ActionFlag = ctp.THOST_FTDC_AF_Delete,
        FrontID = login.FrontID, SessionID = login.SessionID + 99, OrderRef = resting.OrderRef,
    }))
    local bad_cancel = wait_for("OnRspOrderAction", bad_cancel_req, 4)
    assert(bad_cancel.field and bad_cancel.field.OrderRef == resting.OrderRef)
    local bad_exch_req = assert(trader:req("OrderAction", {
        InstrumentID = "rb2701", ActionFlag = ctp.THOST_FTDC_AF_Delete,
        ExchangeID = "DCE", OrderSysID = resting.OrderSysID,
    }))
    local bad_exch = wait_for("OnRspOrderAction", bad_exch_req, 4)
    assert(bad_exch.field and bad_exch.field.OrderSysID == resting.OrderSysID)

    -- Cancel by FrontID+SessionID+OrderRef succeeds.
    local cancel_by_ref = assert(trader:req("OrderAction", {
        InstrumentID = "rb2701", ActionFlag = ctp.THOST_FTDC_AF_Delete,
        FrontID = resting.FrontID, SessionID = resting.SessionID, OrderRef = resting.OrderRef,
    }))
    assert(cancel_by_ref > 0)
    local canceled = wait_for("OnRtnOrder").field
    assert(canceled.OrderRef == resting.OrderRef and canceled.OrderSysID == resting.OrderSysID)
    assert(canceled.OrderStatus == string.byte("5") and canceled.VolumeTraded == 0)
    local order = assert(book:on_rtn_order(canceled))
    assert(order.terminal and order.state == "canceled")
    print("CTP two-stage OnRtnOrder, non-null rejection fields, and Front+Session+Ref cancel confirmed")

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
    assert(#positions == 2 and positions[1].PositionCost > 0 and positions[1].UseMargin > 0 and #query("QryTrade") == 0)
    print("CTP contract catalog, positions with cost/margin, depth and missing-quote response confirmed")

    local function fill(symbol, price, volume, offset, expected_price, expected_volume, expected_status)
        local id = assert(trader:order_insert(symbol, price, volume, offset))
        local _, accepted = wait_two_stage(book, id.OrderRef, "3")
        local trade = wait_for("OnRtnTrade").field
        assert(trade.OrderSysID == accepted.OrderSysID and trade.ExchangeID == accepted.ExchangeID)
        assert(trade.Volume == expected_volume and trade.Price == expected_price and #trade.TradeID > 0)
        assert(book:on_rtn_trade(trade))
        local updated = wait_for("OnRtnOrder").field
        assert(updated.OrderStatus == string.byte(expected_status) and updated.VolumeTraded == expected_volume)
        assert(book:on_rtn_order(updated))
        return updated
    end

    -- Immediate limit orders fill full volume at their specified limit price, ignoring ask_volume=2.
    local opened = fill("rb2701", 3502, 3, "0", 3502, 3, "0")
    local by_symbol = {InstrumentID = "rb2701"}
    positions = query("QryInvestorPosition", by_symbol)
    assert(#positions == 2 and positions[1].TodayPosition == 3 and positions[2].YdPosition == 2)
    fill("rb2701", 3499, -3, "3", 3499, 3, "0")
    positions = query("QryInvestorPosition", by_symbol)
    assert(#positions == 1 and positions[1].PositionDate == ctp.THOST_FTDC_PSD_History)
    assert(positions[1].PosiDirection == ctp.THOST_FTDC_PD_Long and positions[1].Position == 2)
    local orders, trades = query("QryOrder", by_symbol), query("QryTrade", by_symbol)
    assert(#orders == 3 and orders[2].OrderSysID == opened.OrderSysID and orders[2].VolumeTraded == 3)
    assert(orders[2].OrderStatus == string.byte("0") and orders[3].OrderStatus == string.byte("0"))
    assert(#trades == 2 and trades[1].OrderSysID == opened.OrderSysID and trades[2].Volume == 3)
    assert(trades[1].TradeID ~= trades[2].TradeID and trades[2].OffsetFlag == ctp.THOST_FTDC_OF_CloseToday)

    -- Close 2 of 3 short m2701 immediately at 2901, then freeze the last 1 lot with a conditional close.
    fill("m2701", 2901, 2, "1", 2901, 2, "0")
    local cond_close_ref = assert(trader:next_order_ref())
    assert(trader:req("OrderInsert", {
        InstrumentID = "m2701", OrderRef = cond_close_ref, Direction = ctp.THOST_FTDC_D_Buy,
        CombOffsetFlag = "1", CombHedgeFlag = "1", VolumeTotalOriginal = 1,
        LimitPrice = 2901, StopPrice = 3000, OrderPriceType = ctp.THOST_FTDC_OPT_LimitPrice,
        TimeCondition = ctp.THOST_FTDC_TC_GFD, VolumeCondition = ctp.THOST_FTDC_VC_AV,
        ContingentCondition = ctp.THOST_FTDC_CC_LastPriceGreaterThanStopPrice,
    }) > 0)
    local _, close = wait_two_stage(book, cond_close_ref, "b")
    by_symbol = {InstrumentID = "m2701"}
    positions = query("QryInvestorPosition", by_symbol)
    assert(#positions == 1 and positions[1].Position == 1 and positions[1].LongFrozen == 1)
    local overclose = assert(trader:order_insert("m2701", 2901, 1, "3"))
    local overclose_rsp = wait_for("OnRspOrderInsert", overclose.RequestID, 6)
    assert(overclose_rsp.field and overclose_rsp.field.OrderRef == overclose.OrderRef)
    assert(trader:order_cancel(close) > 0)
    wait_for("OnRtnOrder")
    positions = query("QryInvestorPosition", by_symbol)
    assert(#positions == 1 and positions[1].Position == 1 and positions[1].LongFrozen == 0)
    print("CTP immediate limit fills, close reservations, cancellation, and filtered order/trade queries confirmed")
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
    local _, stop = wait_two_stage(book, stop_ref, "b")
    assert(stop.StopPrice == 3900.4 and stop.ContingentCondition == condition)
    local index = assert(trader:order_insert("IF2701", 3900.2, 2, "0"))
    local _, idx_acc = wait_two_stage(book, index.OrderRef, "3")
    local idx_trade = wait_for("OnRtnTrade").field
    local idx_done = wait_for("OnRtnOrder").field
    assert(idx_trade.OrderSysID == idx_acc.OrderSysID and idx_trade.Volume == 2 and idx_trade.Price == 3900.2)
    assert(idx_done.OrderStatus == string.byte("0") and idx_done.VolumeTraded == 2)
    assert(book:on_rtn_trade(idx_trade) and book:on_rtn_order(idx_done))
    step(1, login.TradingDay)
    step(2, login.TradingDay)
    local triggered = wait_for("OnRtnOrder").field
    assert(triggered.OrderRef == stop_ref and triggered.OrderStatus == string.byte("3"))
    local stop_trade = wait_for("OnRtnTrade").field
    assert(stop_trade.OrderRef == stop_ref and stop_trade.Price == 3900.4 and stop_trade.Volume == 1)
    assert(wait_for("OnRtnOrder").field.OrderStatus == string.byte("0"))
    local marked = assert(query("QryTradingAccount")[1])
    assert(marked.CurrMargin > 0 and marked.FrozenMargin == 0 and marked.PositionProfit > 0)
    print("CTP received immediate limit fill and asynchronous conditional trigger fill, then queried marked equity and margin")

    trader:stop()
    trader = ctp.new_trader(config)
    assert(trader:start())
    wait_for("OnFrontConnected")
    wait_for("OnRspAuthenticate")
    local reconnected = wait_for("OnRspUserLogin").field
    -- RESTART private stream replays day orders and trades before OnRspSettlementInfoConfirm.
    local replayed_orders, replayed_trades = 0, 0
    local settled = false
    local deadline = uv.hrtime() + 5000000000
    while not settled and uv.hrtime() < deadline do
        local ev = trader:recv(false)
        if ev then
            if ev.func_name == "OnRtnOrder" then replayed_orders = replayed_orders + 1
            elseif ev.func_name == "OnRtnTrade" then replayed_trades = replayed_trades + 1
            elseif ev.func_name == "OnRspSettlementInfoConfirm" then settled = true
            end
        else
            ffi.C.usleep(10000)
        end
    end
    assert(settled and replayed_orders == 7 and replayed_trades == 5,
        string.format("expected 7 orders and 5 trades replayed, got %d/%d", replayed_orders, replayed_trades))
    assert(reconnected.SessionID ~= login.SessionID and tonumber(reconnected.MaxOrderRef) == tonumber(index.OrderRef))
    local filter = { InstrumentID = "IF2701" }
    local recovered = query("QryOrder", filter)
    assert(#recovered == 2 and recovered[1].StopPrice == 3900.4)
    local previous = recovered[2]
    assert(previous.SessionID == login.SessionID and previous.OrderRef == index.OrderRef and previous.VolumeTraded == 2)
    assert(#query("QryTrade", filter) == 2 and query("QryInvestorPosition", filter)[1].Position == 3)

    -- LastPrice IOC fills full 2 lots at quote.last (3900.4), ignoring ask_volume.
    local ioc = assert(trader:order_insert("IF2701", 0, 2, "0"))
    assert(tonumber(ioc.OrderRef) > tonumber(index.OrderRef))
    local _, accepted = wait_two_stage(book, ioc.OrderRef, "3")
    assert(accepted.OrderPriceType == ctp.THOST_FTDC_OPT_LastPrice and accepted.TimeCondition == ctp.THOST_FTDC_TC_IOC)
    local trade = wait_for("OnRtnTrade").field
    assert(trade.OrderRef == ioc.OrderRef and trade.Volume == 2 and trade.Price == 3900.4)
    assert(wait_for("OnRtnOrder").field.OrderStatus == string.byte("0"))
    print("CTP reconnect replayed private stream, recovered history, and LastPrice IOC filled full volume")

    -- Conditional order expires cleanly on day roll.
    local gfd_ref = assert(trader:next_order_ref())
    assert(trader:req("OrderInsert", {
        InstrumentID = "IF2701", OrderRef = gfd_ref, Direction = ctp.THOST_FTDC_D_Buy,
        CombOffsetFlag = "0", CombHedgeFlag = "1", VolumeTotalOriginal = 1,
        LimitPrice = 3900, StopPrice = 4000, OrderPriceType = ctp.THOST_FTDC_OPT_LimitPrice,
        TimeCondition = ctp.THOST_FTDC_TC_GFD, VolumeCondition = ctp.THOST_FTDC_VC_AV,
        ContingentCondition = ctp.THOST_FTDC_CC_LastPriceGreaterThanStopPrice,
    }) > 0)
    wait_two_stage(book, gfd_ref, "b")
    local next_day = "20270105"
    step(3, next_day)
    local expired = wait_for("OnRtnOrder").field
    assert(expired.OrderRef == gfd_ref and expired.OrderStatus == string.byte("5"))
    assert(expired.TradingDay == login.TradingDay)
    local settled_acct = assert(query("QryTradingAccount")[1])
    assert(settled_acct.TradingDay == next_day and settled_acct.PositionProfit == 0 and settled_acct.FrozenMargin == 0)
    assert(settled_acct.PreBalance == settled_acct.Balance)
    -- Day roll archives prior day orders and trades, matching real CTP intraday queries.
    assert(#query("QryOrder", filter) == 0 and #query("QryTrade", filter) == 0)
    step(4, next_day)
    local next_depth = assert(query("QryDepthMarketData", {InstrumentID = "rb2701"})[1])
    assert(next_depth.TradingDay == next_day)
    print("CTP received GFD expiry and queried the rolled account, current depth and clean new-day ledger")
end)
trader:stop()
assert(ok, err)
