-- Exercise the existing ctp.luajit build against the paperctp loopback front.
local ctp = require "ctp"
local ffi = require "ffi"
local uv = require "luv"
ffi.cdef("int usleep(unsigned int);")

local port = tonumber(arg[1])
assert(port and port % 1 == 0 and port >= 1 and port <= 65535, "expected a TCP port")
local mode = arg[2]
assert(mode == "production" or mode == "evaluation", "expected production or evaluation")

local trader = ctp.new_trader {
    front_addr = "tcp://127.0.0.1:" .. port,
    broker = "9999",
    user = "paper",
    pass = "paper",
    app_id = "paper",
    auth_code = "0000000000000000",
    production = mode == "production",
}
assert(trader:start())

local deadline = uv.hrtime() + 4000000000
local ok, err = pcall(function ()
    repeat
        local event = trader:recv(false)
        if event then
            assert(event.func_name ~= "OnFrontConnected", "unexpected successful front authentication")
            if event.func_name == "OnRspError" then
                assert(event.rsp_info.ErrorID == 9001, "unexpected error code")
                assert(event.rsp_info.ErrorMsg == "paperctp: no authorized front signer", "unexpected error message")
                print(mode .. " SDK received OnRspError 9001 from paperctp")
                return
            end
        else
            ffi.C.usleep(10000)
        end
    until uv.hrtime() >= deadline
    error("timed out waiting for the SDK handshake response")
end)
trader:stop()
assert(ok, err)
