-- 查询全市场期货合约 Instrument 信息，以 JSON 写到 stdout：
--
--   luajit tools/dump_instruments.lua <profile>
--
-- 直接使用 ctp.new_trader（避免 trader 模板 10s 单次查询超时限制，全市场查询含期权包体较大）。
-- profile 是 ~/.ctp.luajit/accounts.lua 里 trader 下的名字（如 simnow-7x24）。
local ctp = require "ctp"
local accounts = require "ctp.accounts"
local cjson = require "cjson"
local ffi = require "ffi"
local uv = require "luv"

ffi.cdef("int usleep(unsigned int);")
cjson.encode_invalid_numbers("null")

local profile = arg[1]
if not profile or profile == "" or arg[2] ~= nil then
    io.stderr:write("usage: luajit tools/dump_instruments.lua <profile>\n")
    os.exit(2)
end

local server = accounts.trader and accounts.trader[profile]
if not server then
    io.stderr:write("no trader profile " .. profile .. " in ~/.ctp.luajit/accounts.lua\n")
    os.exit(1)
end

local trader = ctp.new_trader(server)
local ok_start, start_err = trader:start()
if not ok_start then
    io.stderr:write("trader start failed: " .. tostring(start_err) .. "\n")
    os.exit(1)
end

local function recv_until(timeout_sec, on_event)
    local deadline = uv.hrtime() + timeout_sec * 1e9
    while uv.hrtime() < deadline do
        local ev = trader:recv(false)
        if ev then
            local done, err = on_event(ev)
            if err then return nil, err end
            if done then return true end
        else
            ffi.C.usleep(5000)
        end
    end
    return nil, "timed out after " .. tostring(timeout_sec) .. "s"
end

local trading_day = ""
local futures = {}
local total_rows = 0

local ok, err = pcall(function()
    local ready, rerr = recv_until(15, function(ev)
        local info = ev.rsp_info
        if info and info.ErrorID ~= 0 then
            return nil, string.format("%s failed (%d %s)", ev.func_name, info.ErrorID, info.ErrorMsg or "")
        end
        if ev.func_name == "OnRspUserLogin" and ev.field then
            trading_day = ev.field.TradingDay or ""
        elseif ev.func_name == "OnRspSettlementInfoConfirm" then
            return true
        end
    end)
    assert(ready, rerr)

    local req_id, qerr = trader:req("QryInstrument", {})
    assert(req_id and req_id > 0, "QryInstrument req failed: " .. tostring(qerr))

    local done, derr = recv_until(120, function(ev)
        if ev.func_name == "OnRspQryInstrument" and ev.req_id == req_id then
            local info = ev.rsp_info
            if info and info.ErrorID ~= 0 then
                return nil, string.format("OnRspQryInstrument error (%d %s)", info.ErrorID, info.ErrorMsg or "")
            end
            if ev.field then
                total_rows = total_rows + 1
                if ev.field.ProductClass == ctp.THOST_FTDC_PC_Futures then
                    futures[#futures + 1] = ev.field
                end
            end
            if ev.is_last then
                return true
            end
        elseif ev.func_name == "OnRspError" and ev.req_id == req_id then
            local info = ev.rsp_info
            return nil, string.format("OnRspError (%d %s)", info and info.ErrorID or -1, info and info.ErrorMsg or "")
        end
    end)
    assert(done, derr)
end)

trader:stop()
if not ok then
    io.stderr:write("dump_instruments failed: " .. tostring(err) .. "\n")
    os.exit(1)
end

io.stderr:write(string.format("dump_instruments | profile=%s trading_day=%s total=%d futures=%d\n",
    profile, trading_day, total_rows, #futures))
io.stdout:write(cjson.encode({
    profile = profile,
    trading_day = trading_day,
    total_rows = total_rows,
    count = #futures,
    instruments = futures,
}), "\n")
io.stdout:flush()
