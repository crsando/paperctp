#include "autostub.h"

#include <arpa/inet.h>
#include <fcntl.h>
#include <netdb.h>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>

#include <algorithm>
#include <atomic>
#include <cerrno>
#include <charconv>
#include <chrono>
#include <cmath>
#include <condition_variable>
#include <cstring>
#include <deque>
#include <iomanip>
#include <initializer_list>
#include <locale>
#include <memory>
#include <mutex>
#include <optional>
#include <sstream>
#include <string>
#include <string_view>
#include <thread>
#include <unordered_map>
#include <vector>

namespace paperctp {
namespace {

constexpr std::size_t max_line = 4096;
constexpr std::size_t max_pending = 1024;
constexpr int disconnected = 0x1001;
using Fields = std::vector<std::string>;
using Clock = std::chrono::steady_clock;

struct Pending {
    std::string command;
    std::string order_ref;
    std::optional<CThostFtdcInputOrderField> input_order;
    std::optional<CThostFtdcInputOrderActionField> input_action;
};

struct State {
    std::recursive_mutex spi_mutex;
    CThostFtdcTraderSpi *spi = nullptr;
    std::atomic<bool> stopping{false};

    std::mutex mutex;
    std::condition_variable done;
    bool started = false;
    bool finished = false;
    bool connected = false;
    std::thread::id worker_id;
    std::string host;
    int port = 0;
    std::string private_resume = "QUICK";
    std::deque<std::string> outgoing;
    std::unordered_map<int, Pending> pending;
    std::string trading_day;

    // Self-pipe to wake poll() immediately when outgoing data arrives or stopping.
    int wake_read = -1;
    int wake_write = -1;

    // These fields are owned by the worker.
    std::string broker;
    std::string user;
    int front_id = 0;
    int session_id = 0;

    State() {
        int fds[2];
        if (pipe(fds) == 0) {
            if (fcntl(fds[0], F_SETFL, O_NONBLOCK) == 0 && fcntl(fds[0], F_SETFD, FD_CLOEXEC) == 0 &&
                fcntl(fds[1], F_SETFL, O_NONBLOCK) == 0 && fcntl(fds[1], F_SETFD, FD_CLOEXEC) == 0) {
                wake_read = fds[0];
                wake_write = fds[1];
            } else {
                close(fds[0]);
                close(fds[1]);
            }
        }
    }

    ~State() {
        if (wake_read >= 0) close(wake_read);
        if (wake_write >= 0) close(wake_write);
    }

    void wake() const {
        if (wake_write >= 0) {
            const char byte = 1;
            while (write(wake_write, &byte, 1) < 0 && errno == EINTR) {}
        }
    }

    void drain_wake() const {
        if (wake_read >= 0) {
            char buffer[64];
            while (read(wake_read, buffer, sizeof(buffer)) > 0) {}
        }
    }

    template<class Callback>
    void notify(Callback callback) {
        std::lock_guard<std::recursive_mutex> lock(spi_mutex);
        if (!stopping && spi) {
            callback(*spi);
        }
    }

    bool consume(int id, std::initializer_list<std::string_view> commands, bool last = true,
                 Pending *out = nullptr) {
        std::lock_guard<std::mutex> lock(mutex);
        const auto entry = pending.find(id);
        if (entry == pending.end()) {
            return false;
        }
        const bool match = std::any_of(commands.begin(), commands.end(),
                                       [&](std::string_view cmd) { return entry->second.command == cmd; });
        if (!match) {
            return false;
        }
        if (out) {
            *out = last ? std::move(entry->second) : entry->second;
        }
        if (last) {
            pending.erase(entry);
        }
        return true;
    }

    bool consume(int id, std::string_view command, bool last = true, Pending *out = nullptr) {
        return consume(id, {command}, last, out);
    }
};

template<std::size_t N>
std::string field(const char (&value)[N]) {
    return std::string(value, std::find(value, value + N, '\0'));
}

std::string char_field(char value) {
    return value ? std::string(1, value) : std::string{};
}

template<std::size_t N>
void set(char (&destination)[N], const std::string &value) {
    const auto size = std::min(N - 1, value.size());
    std::memcpy(destination, value.data(), size);
    destination[size] = '\0';
}

bool integer(std::string_view text, int &value) {
    const char *end = text.data() + text.size();
    const auto parsed = std::from_chars(text.data(), end, value);
    return parsed.ec == std::errc{} && parsed.ptr == end;
}

bool decimal(const std::string &text, double &value) {
    std::istringstream input(text);
    input.imbue(std::locale::classic());
    input >> std::noskipws >> value;
    return input && input.eof() && std::isfinite(value);
}

std::string price_text(double value) {
    if (value == 0.0) {
        return "0";
    }
    std::ostringstream output;
    output.imbue(std::locale::classic());
    output << std::fixed << std::setprecision(8) << value;
    std::string text = output.str();
    text.erase(text.find_last_not_of('0') + 1);
    if (text.back() == '.') {
        text.pop_back();
    }
    return text;
}

Fields split(std::string_view line) {
    Fields fields;
    for (;;) {
        const auto tab = line.find('\t');
        fields.emplace_back(line.substr(0, tab));
        if (tab == std::string_view::npos) {
            return fields;
        }
        line.remove_prefix(tab + 1);
    }
}

int queue(State &state, int id, const char *command, std::initializer_list<std::string> fields,
          std::string order_ref = {},
          std::optional<CThostFtdcInputOrderField> input_order = std::nullopt,
          std::optional<CThostFtdcInputOrderActionField> input_action = std::nullopt) {
    if (id < 0) {
        return -1;
    }
    std::string line = std::string(command) + '\t' + std::to_string(id);
    for (const auto &value : fields) {
        if (std::any_of(value.begin(), value.end(), [](unsigned char c) { return c < 32 || c > 126; })) {
            return -1;
        }
        line += '\t';
        line += value;
    }
    if (line.size() >= max_line) {
        return -1;
    }
    line += '\n';
    {
        std::lock_guard<std::mutex> lock(state.mutex);
        if (state.stopping || !state.connected || state.pending.count(id) != 0) {
            return -1;
        }
        if (state.pending.size() >= max_pending) {
            return -2;
        }
        if (!order_ref.empty() && std::any_of(state.pending.begin(), state.pending.end(), [&](const auto &entry) {
                return entry.second.command == command && entry.second.order_ref == order_ref;
            })) {
            return -1;
        }
        state.pending.emplace(id, Pending{command, std::move(order_ref), std::move(input_order),
                                          std::move(input_action)});
        state.outgoing.push_back(std::move(line));
    }
    state.wake();
    return 0;
}

template<class Record>
void set_identity(Record &record, const State &state) {
    set(record.BrokerID, state.broker);
    set(record.InvestorID, state.user);
    set(record.TradingDay, state.trading_day);
}

bool parse_order(const State &state, const Fields &f, std::size_t offset, CThostFtdcOrderField &order) {
    if (f.size() != offset + 21) return false;
    const auto *p = f.data() + offset;
    if (p[4].size() != 1 || p[5].size() != 1 || p[9].size() != 1 ||
        p[14].size() != 1 || p[15].size() != 1 || p[16].size() != 1 || p[17].size() != 1 ||
        p[20].size() != 1 ||
        !decimal(p[6], order.LimitPrice) || !integer(p[7], order.VolumeTotalOriginal) ||
        !integer(p[8], order.VolumeTraded) || order.VolumeTraded < 0 ||
        order.VolumeTraded > order.VolumeTotalOriginal || !integer(p[10], order.RequestID) ||
        !integer(p[13], order.SessionID) || !decimal(p[18], order.StopPrice) ||
        !integer(p[19], order.FrontID)) {
        return false;
    }
    set_identity(order, state);
    set(order.UserID, state.user);
    set(order.InstrumentID, p[0]);
    set(order.ExchangeInstID, p[0]);
    set(order.ExchangeID, p[1]);
    set(order.OrderRef, p[2]);
    set(order.OrderSysID, p[3]);
    set(order.TradingDay, p[12]);
    set(order.InsertDate, p[12]);
    set(order.InsertTime, p[11]);
    order.Direction = p[4][0];
    order.CombOffsetFlag[0] = p[5][0];
    order.CombHedgeFlag[0] = THOST_FTDC_HF_Speculation;
    order.OrderSubmitStatus = p[20][0];
    order.OrderStatus = p[9][0];
    order.VolumeTotal = order.VolumeTotalOriginal - order.VolumeTraded;
    order.OrderPriceType = p[14][0];
    order.TimeCondition = p[15][0];
    order.VolumeCondition = p[16][0];
    order.ContingentCondition = p[17][0];
    return true;
}

bool parse_trade(const State &state, const Fields &f, std::size_t offset, CThostFtdcTradeField &trade) {
    if (f.size() != offset + 11) return false;
    const auto *p = f.data() + offset;
    if (p[5].size() != 1 || p[6].size() != 1 || !decimal(p[7], trade.Price) ||
        !integer(p[8], trade.Volume) || trade.Volume <= 0) {
        return false;
    }
    set_identity(trade, state);
    set(trade.UserID, state.user);
    set(trade.InstrumentID, p[0]);
    set(trade.ExchangeInstID, p[0]);
    set(trade.ExchangeID, p[1]);
    set(trade.OrderRef, p[2]);
    set(trade.OrderSysID, p[3]);
    set(trade.TradeID, p[4]);
    set(trade.TradingDay, p[10]);
    set(trade.TradeDate, p[10]);
    set(trade.TradeTime, p[9]);
    trade.Direction = p[5][0];
    trade.OffsetFlag = p[6][0];
    trade.HedgeFlag = THOST_FTDC_HF_Speculation;
    trade.TradeType = THOST_FTDC_TRDT_Common;
    return true;
}

bool parse_position(const State &state, const Fields &f, std::size_t offset,
                    CThostFtdcInvestorPositionField &position) {
    if (f.size() != offset + 12) return false;
    const auto *p = f.data() + offset;
    int frozen = 0;
    if (p[2].size() != 1 || p[3].size() != 1 || !integer(p[4], position.Position) ||
        !integer(p[5], position.TodayPosition) || !integer(p[6], position.YdPosition) ||
        !integer(p[7], frozen) || !decimal(p[8], position.PositionCost) ||
        !decimal(p[9], position.OpenCost) || !decimal(p[10], position.UseMargin) ||
        !decimal(p[11], position.PositionProfit)) {
        return false;
    }
    set_identity(position, state);
    set(position.InstrumentID, p[0]);
    set(position.ExchangeID, p[1]);
    position.PosiDirection = p[2][0];
    position.PositionDate = p[3][0];
    position.HedgeFlag = THOST_FTDC_HF_Speculation;
    if (position.PosiDirection == THOST_FTDC_PD_Long) position.ShortFrozen = frozen;
    else position.LongFrozen = frozen;
    return true;
}

bool parse_instrument(const State &, const Fields &f, std::size_t offset,
                      CThostFtdcInstrumentField &instrument) {
    if (f.size() != offset + 5) return false;
    const auto *p = f.data() + offset;
    if (!decimal(p[3], instrument.PriceTick) || !integer(p[4], instrument.VolumeMultiple)) return false;
    set(instrument.InstrumentID, p[0]);
    set(instrument.ExchangeInstID, p[0]);
    set(instrument.ExchangeID, p[1]);
    set(instrument.ProductID, p[2]);
    instrument.ProductClass = THOST_FTDC_PC_Futures;
    instrument.IsTrading = 1;
    return true;
}

bool parse_depth(const State &state, const Fields &f, std::size_t offset,
                 CThostFtdcDepthMarketDataField &depth) {
    if (f.size() != offset + 10) return false;
    const auto *p = f.data() + offset;
    if (!decimal(p[2], depth.BidPrice1) || !decimal(p[3], depth.AskPrice1) ||
        !decimal(p[4], depth.LastPrice) || !decimal(p[5], depth.LowerLimitPrice) ||
        !decimal(p[6], depth.UpperLimitPrice) || !integer(p[7], depth.BidVolume1) ||
        !integer(p[8], depth.AskVolume1)) {
        return false;
    }
    set(depth.InstrumentID, p[0]);
    set(depth.ExchangeInstID, p[0]);
    set(depth.ExchangeID, p[1]);
    set(depth.TradingDay, state.trading_day);
    set(depth.ActionDay, state.trading_day);
    set(depth.UpdateTime, p[9]);
    return true;
}

template<class Record>
bool query_row(State &state, const Fields &f, int id, CThostFtdcRspInfoField &info,
               bool (*parse)(const State &, const Fields &, std::size_t, Record &),
               void (CThostFtdcTraderSpi::*callback)(Record *, CThostFtdcRspInfoField *, int, bool)) {
    if (f.size() < 3 || (f[2] != "0" && f[2] != "1")) return false;
    Record record{};
    if (!parse(state, f, 3, record)) return false;
    const bool last = f[2] == "1";
    if (state.consume(id, f[0], last)) {
        state.notify([&](auto &spi) { (spi.*callback)(&record, &info, id, last); });
    }
    return true;
}

bool response(State &state, const Fields &f) {
    if (f[0] == "DAY" && f.size() == 3 && f[1].empty()) {
        std::lock_guard<std::mutex> lock(state.mutex);
        state.trading_day = f[2];
        return true;
    }
    if (f[0] == "TRADE") {
        CThostFtdcTradeField trade{};
        if (!parse_trade(state, f, 1, trade)) return false;
        state.notify([&](auto &spi) { spi.OnRtnTrade(&trade); });
        return true;
    }
    if (f[0] == "ORDER" && f.size() >= 2) {
        CThostFtdcOrderField order{};
        if (!parse_order(state, f, 2, order)) return false;
        if (!f[1].empty()) {
            int id = 0;
            if (!integer(f[1], id)) return false;
            state.consume(id, {"INSERT", "CANCEL"});
        }
        state.notify([&](auto &spi) { spi.OnRtnOrder(&order); });
        return true;
    }
    int id = 0;
    if (f.size() < 2 || !integer(f[1], id)) {
        return false;
    }
    CThostFtdcRspInfoField info{};
    const bool error = f[0] == "ERROR" && f.size() == 5 && integer(f[3], info.ErrorID) && info.ErrorID != 0;
    if (error || (f[0] == "EMPTY" && f.size() == 3)) {
        if (error) set(info.ErrorMsg, f[4]);
        Pending consumed;
        if (state.consume(id, f[2], true, &consumed)) {
            const auto &command = f[2];
            state.notify([&](auto &spi) {
                if (command == "AUTH") spi.OnRspAuthenticate(nullptr, &info, id, true);
                else if (command == "LOGIN") spi.OnRspUserLogin(nullptr, &info, id, true);
                else if (command == "SETTLE") spi.OnRspSettlementInfoConfirm(nullptr, &info, id, true);
                else if (command == "ACCOUNT") spi.OnRspQryTradingAccount(nullptr, &info, id, true);
                else if (command == "INSTRUMENT") spi.OnRspQryInstrument(nullptr, &info, id, true);
                else if (command == "DEPTH") spi.OnRspQryDepthMarketData(nullptr, &info, id, true);
                else if (command == "POSITIONS") spi.OnRspQryInvestorPosition(nullptr, &info, id, true);
                else if (command == "ORDERS") spi.OnRspQryOrder(nullptr, &info, id, true);
                else if (command == "TRADES") spi.OnRspQryTrade(nullptr, &info, id, true);
                else if (command == "INSERT")
                    spi.OnRspOrderInsert(consumed.input_order ? &*consumed.input_order : nullptr, &info, id, true);
                else if (command == "CANCEL")
                    spi.OnRspOrderAction(consumed.input_action ? &*consumed.input_action : nullptr, &info, id, true);
                else spi.OnRspError(&info, id, true);
            });
        }
        return true;
    }
    if (f[0] == "AUTH" && f.size() == 5) {
        CThostFtdcRspAuthenticateField auth{};
        set(auth.BrokerID, f[2]);
        set(auth.UserID, f[3]);
        set(auth.AppID, f[4]);
        if (state.consume(id, f[0])) {
            state.notify([&](auto &spi) { spi.OnRspAuthenticate(&auth, &info, id, true); });
        }
        return true;
    }
    if (f[0] == "LOGIN" && f.size() == 8) {
        CThostFtdcRspUserLoginField login{};
        if (!integer(f[5], login.FrontID) || !integer(f[6], login.SessionID)) {
            return false;
        }
        set(login.BrokerID, f[2]);
        set(login.UserID, f[3]);
        set(login.TradingDay, f[4]);
        set(login.MaxOrderRef, f[7]);
        if (state.consume(id, f[0])) {
            state.broker = f[2];
            state.user = f[3];
            state.front_id = login.FrontID;
            state.session_id = login.SessionID;
            {
                std::lock_guard<std::mutex> lock(state.mutex);
                state.trading_day = login.TradingDay;
            }
            state.notify([&](auto &spi) { spi.OnRspUserLogin(&login, &info, id, true); });
        }
        return true;
    }
    if (f[0] == "SETTLE" && f.size() == 6) {
        CThostFtdcSettlementInfoConfirmField settlement{};
        set(settlement.BrokerID, f[2]);
        set(settlement.InvestorID, f[3]);
        set(settlement.ConfirmDate, f[4]);
        set(settlement.ConfirmTime, f[5]);
        if (state.consume(id, f[0])) {
            state.notify([&](auto &spi) { spi.OnRspSettlementInfoConfirm(&settlement, &info, id, true); });
        }
        return true;
    }
    if (f[0] == "ACCOUNT" && f.size() == 13) {
        CThostFtdcTradingAccountField account{};
        if (!decimal(f[4], account.Balance) || !decimal(f[5], account.Available) ||
            !decimal(f[6], account.CurrMargin) || !decimal(f[7], account.FrozenMargin) ||
            !decimal(f[8], account.Commission) || !decimal(f[9], account.CloseProfit) ||
            !decimal(f[10], account.PositionProfit) || !decimal(f[11], account.FrozenCommission) ||
            !decimal(f[12], account.PreBalance)) {
            return false;
        }
        set(account.BrokerID, f[2]);
        set(account.AccountID, f[3]);
        set(account.TradingDay, state.trading_day);
        set(account.CurrencyID, "CNY");
        if (state.consume(id, f[0])) {
            state.notify([&](auto &spi) { spi.OnRspQryTradingAccount(&account, &info, id, true); });
        }
        return true;
    }
    if (f[0] == "INSTRUMENT") {
        return query_row(state, f, id, info, parse_instrument, &CThostFtdcTraderSpi::OnRspQryInstrument);
    }
    if (f[0] == "DEPTH") {
        return query_row(state, f, id, info, parse_depth, &CThostFtdcTraderSpi::OnRspQryDepthMarketData);
    }
    if (f[0] == "POSITIONS") {
        return query_row(state, f, id, info, parse_position, &CThostFtdcTraderSpi::OnRspQryInvestorPosition);
    }
    if (f[0] == "ORDERS") {
        return query_row(state, f, id, info, parse_order, &CThostFtdcTraderSpi::OnRspQryOrder);
    }
    if (f[0] == "TRADES") {
        return query_row(state, f, id, info, parse_trade, &CThostFtdcTraderSpi::OnRspQryTrade);
    }
    return false;
}

class Socket {
public:
    Socket() = default;
    explicit Socket(int descriptor) : fd(descriptor) {}
    ~Socket() { reset(); }
    Socket(const Socket &) = delete;
    Socket &operator=(const Socket &) = delete;
    Socket(Socket &&other) noexcept : fd(other.fd) { other.fd = -1; }
    Socket &operator=(Socket &&other) noexcept {
        if (this != &other) {
            reset(other.fd);
            other.fd = -1;
        }
        return *this;
    }
    void reset(int descriptor = -1) {
        if (fd >= 0) close(fd);
        fd = descriptor;
    }
    int fd = -1;
};

struct AddrInfo {
    addrinfo *list = nullptr;
    ~AddrInfo() { if (list) freeaddrinfo(list); }
};

bool temporary_error() {
    return errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK;
}

void wait_backoff(State &state, int delay_ms) {
    const auto deadline = Clock::now() + std::chrono::milliseconds(delay_ms);
    while (!state.stopping) {
        const auto remaining = std::chrono::duration_cast<std::chrono::milliseconds>(
            deadline - Clock::now()).count();
        if (remaining <= 0) {
            return;
        }
        if (state.wake_read >= 0) {
            pollfd pfd{state.wake_read, POLLIN, 0};
            const int ready = poll(&pfd, 1, static_cast<int>(remaining));
            if (ready > 0 && (pfd.revents & POLLIN)) {
                state.drain_wake();
            }
        } else {
            std::this_thread::sleep_for(std::chrono::milliseconds(std::min<long long>(remaining, 20)));
        }
    }
}

Socket connect_front(State &state, const std::string &host, int port, Clock::time_point deadline) {
    addrinfo hints{};
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    AddrInfo resolved;
    const std::string port_text = std::to_string(port);
    if (getaddrinfo(host.c_str(), port_text.c_str(), &hints, &resolved.list) != 0) {
        return Socket{};
    }
    for (const addrinfo *ai = resolved.list; ai != nullptr && !state.stopping; ai = ai->ai_next) {
        Socket candidate(socket(ai->ai_family, ai->ai_socktype, ai->ai_protocol));
        if (candidate.fd < 0 || fcntl(candidate.fd, F_SETFL, O_NONBLOCK) < 0 ||
            fcntl(candidate.fd, F_SETFD, FD_CLOEXEC) < 0) {
            continue;
        }
#ifdef SO_NOSIGPIPE
        const int enabled = 1;
        if (setsockopt(candidate.fd, SOL_SOCKET, SO_NOSIGPIPE, &enabled, sizeof(enabled)) < 0) {
            continue;
        }
#endif
        const int rc = connect(candidate.fd, ai->ai_addr, ai->ai_addrlen);
        if (rc == 0) {
            return candidate;
        }
        if (errno != EINPROGRESS && errno != EINTR) {
            continue;
        }
        const auto attempt_limit = ai->ai_next ? std::min(deadline, Clock::now() + std::chrono::seconds(2)) : deadline;
        while (!state.stopping) {
            const auto remaining = std::chrono::duration_cast<std::chrono::milliseconds>(
                attempt_limit - Clock::now()).count();
            if (remaining <= 0) {
                break;
            }
            const int timeout_ms = static_cast<int>(std::min<long long>(remaining, state.wake_read >= 0 ? remaining : 20));
            pollfd fds[2] = {
                {candidate.fd, POLLOUT, 0},
                {state.wake_read, POLLIN, 0},
            };
            const nfds_t nfds = state.wake_read >= 0 ? 2 : 1;
            const int ready = poll(fds, nfds, timeout_ms);
            if (state.stopping || (ready < 0 && errno != EINTR)) {
                return Socket{};
            }
            if (nfds == 2 && (fds[1].revents & POLLIN)) {
                state.drain_wake();
            }
            if (ready <= 0) {
                continue;
            }
            if (fds[0].revents & (POLLOUT | POLLIN | POLLERR | POLLHUP)) {
                int error = 0;
                socklen_t length = sizeof(error);
                if (getsockopt(candidate.fd, SOL_SOCKET, SO_ERROR, &error, &length) == 0 && error == 0) {
                    return candidate;
                }
                break;
            }
        }
    }
    return Socket{};
}

bool session(State &state, const std::string &host, int port) {
    const auto handshake_deadline = Clock::now() + std::chrono::seconds(5);
    Socket sock = connect_front(state, host, port, handshake_deadline);
    const int fd = sock.fd;
    if (fd < 0) {
        return false;
    }
#ifdef SO_NOSIGPIPE
    constexpr int send_flags = 0;
#else
    constexpr int send_flags = MSG_NOSIGNAL;
#endif
    bool greeted = false;
    std::string incoming;
    std::string outgoing = "HELLO\t3\n";
    std::size_t sent = 0;
    while (!state.stopping) {
        int timeout_ms = state.wake_read >= 0 ? -1 : 20;
        if (!greeted) {
            const auto remaining = std::chrono::duration_cast<std::chrono::milliseconds>(
                handshake_deadline - Clock::now()).count();
            if (remaining <= 0) {
                return false;
            }
            timeout_ms = static_cast<int>(std::min<long long>(remaining, state.wake_read >= 0 ? remaining : 20));
        }
        if (greeted && outgoing.empty()) {
            std::lock_guard<std::mutex> lock(state.mutex);
            if (!state.outgoing.empty()) {
                outgoing = std::move(state.outgoing.front());
                state.outgoing.pop_front();
            }
        }
        pollfd descriptors[2] = {
            {fd, static_cast<short>(POLLIN | (outgoing.empty() ? 0 : POLLOUT)), 0},
            {state.wake_read, POLLIN, 0},
        };
        const nfds_t nfds = state.wake_read >= 0 ? 2 : 1;
        const int ready = poll(descriptors, nfds, timeout_ms);
        if (state.stopping || (ready < 0 && errno != EINTR)) {
            return greeted;
        }
        if (nfds == 2 && (descriptors[1].revents & POLLIN)) {
            state.drain_wake();
        }
        if (ready <= 0) {
            continue;
        }
        if (!outgoing.empty() && (descriptors[0].revents & POLLOUT)) {
            const auto count = send(fd, outgoing.data() + sent, outgoing.size() - sent, send_flags);
            if (count < 0 && !temporary_error()) {
                return greeted;
            }
            if (count > 0) {
                sent += static_cast<std::size_t>(count);
                if (sent == outgoing.size()) {
                    outgoing.clear();
                    sent = 0;
                }
            }
        }
        if (descriptors[0].revents & POLLIN) {
            char buffer[max_line];
            const auto count = recv(fd, buffer, sizeof(buffer), 0);
            if (count == 0 || (count < 0 && !temporary_error())) {
                return greeted;
            }
            if (count > 0) {
                incoming.append(buffer, static_cast<std::size_t>(count));
                std::size_t pos = 0;
                auto newline = incoming.find('\n', pos);
                while (newline != std::string::npos && !state.stopping) {
                    if (newline - pos >= max_line) {
                        return greeted;
                    }
                    const std::string_view line(incoming.data() + pos, newline - pos);
                    pos = newline + 1;
                    if (!greeted) {
                        if (line != "OK" || !outgoing.empty()) {
                            return false;
                        }
                        greeted = true;
                        {
                            std::lock_guard<std::mutex> lock(state.mutex);
                            state.connected = true;
                        }
                        state.notify([](auto &spi) { spi.OnFrontConnected(); });
                    } else if (!response(state, split(line))) {
                        return greeted;
                    }
                    newline = incoming.find('\n', pos);
                }
                if (pos > 0) {
                    incoming.erase(0, pos);
                }
                if (incoming.size() >= max_line) {
                    return greeted;
                }
            }
        } else if (descriptors[0].revents & (POLLERR | POLLHUP | POLLNVAL)) {
            return greeted;
        }
    }
    return greeted;
}

void run(const std::shared_ptr<State> &state) {
    std::string host;
    int port = 0;
    {
        std::lock_guard<std::mutex> lock(state->mutex);
        host = state->host;
        port = state->port;
    }
    if (!host.empty() && port != 0) {
        int backoff_ms = 200;
        while (!state->stopping) {
            const bool was_connected = session(*state, host, port);
            {
                std::lock_guard<std::mutex> lock(state->mutex);
                state->connected = false;
                state->pending.clear();
                state->outgoing.clear();
            }
            state->broker.clear();
            state->user.clear();
            state->front_id = 0;
            state->session_id = 0;
            if (state->stopping) {
                break;
            }
            state->notify([](auto &spi) { spi.OnFrontDisconnected(disconnected); });
            if (was_connected) {
                backoff_ms = 200;
            }
            wait_backoff(*state, backoff_ms);
            backoff_ms = std::min(backoff_ms * 2, 1000);
        }
    } else if (!state->stopping) {
        state->notify([](auto &spi) { spi.OnFrontDisconnected(disconnected); });
    }
    {
        std::lock_guard<std::mutex> lock(state->mutex);
        state->connected = false;
        state->pending.clear();
        state->outgoing.clear();
        state->finished = true;
    }
    state->done.notify_all();
}

class Trader final : public TraderApiAuto {
public:
    void RegisterFront(char *address) override {
        constexpr std::string_view prefix = "tcp://";
        const std::string_view text = address ? address : "";
        std::string_view host;
        std::string_view port_text;
        bool parsed = false;
        if (text.size() > prefix.size() && text.substr(0, prefix.size()) == prefix) {
            const auto endpoint = text.substr(prefix.size());
            if (!endpoint.empty() && endpoint.front() == '[') {
                const auto close = endpoint.find(']');
                if (close != std::string_view::npos && close + 2 <= endpoint.size() && endpoint[close + 1] == ':') {
                    host = endpoint.substr(1, close - 1);
                    port_text = endpoint.substr(close + 2);
                    parsed = true;
                }
            } else {
                const auto colon = endpoint.rfind(':');
                if (colon != std::string_view::npos) {
                    host = endpoint.substr(0, colon);
                    port_text = endpoint.substr(colon + 1);
                    parsed = true;
                }
            }
        }
        int port = 0;
        const bool valid_host = !host.empty() && std::all_of(host.begin(), host.end(), [](unsigned char c) {
            return c > 32 && c < 127 && c != '/';
        });
        const bool valid = parsed && valid_host && !port_text.empty() && port_text.size() <= 5 &&
            port_text.find_first_not_of("0123456789") == std::string_view::npos &&
            integer(port_text, port) && port > 0 && port <= 65535;
        std::lock_guard<std::mutex> lock(state_->mutex);
        if (!state_->started) {
            state_->host = valid ? std::string(host) : std::string{};
            state_->port = valid ? port : 0;
        }
    }

    void RegisterSpi(CThostFtdcTraderSpi *spi) override {
        std::lock_guard<std::recursive_mutex> lock(state_->spi_mutex);
        state_->spi = spi;
    }

#if defined(PAPERCTP_MAC_SDK)
    void SubscribePrivateTopic(THOST_TE_RESUME_TYPE type, int) override {
#else
    void SubscribePrivateTopic(THOST_TE_RESUME_TYPE type) override {
#endif
        std::lock_guard<std::mutex> lock(state_->mutex);
        if (!state_->started) {
            if (type == THOST_TERT_RESTART) {
                state_->private_resume = "RESTART";
            } else if (type == THOST_TERT_RESUME) {
                state_->private_resume = "RESUME";
            } else {
                state_->private_resume = "QUICK";
            }
        }
    }

    void Init() override {
        std::lock_guard<std::mutex> lock(state_->mutex);
        if (!state_->started) {
            worker_ = std::thread(run, state_);
            state_->worker_id = worker_.get_id();
            state_->started = true;
        }
    }

    int Join() override {
        const auto state = state_;
        std::unique_lock<std::mutex> lock(state->mutex);
        if (!state->started || state->worker_id == std::this_thread::get_id()) {
            return -1;
        }
        state->done.wait(lock, [&] { return state->finished; });
        return 0;
    }

    void Release() override {
        state_->stopping = true;
        state_->wake();
        if (worker_.joinable()) {
            if (worker_.get_id() == std::this_thread::get_id()) {
                worker_.detach();
            } else {
                worker_.join();
            }
        }
        delete this;
    }

    const char *GetTradingDay() override {
        thread_local char day[9];
        std::lock_guard<std::mutex> lock(state_->mutex);
        set(day, state_->trading_day);
        return day;
    }

    int ReqAuthenticate(CThostFtdcReqAuthenticateField *request, int id) override {
        return request ? queue(*state_, id, "AUTH", {field(request->BrokerID), field(request->UserID),
                                                      field(request->AppID)}) : -1;
    }

    int ReqUserLogin(CThostFtdcReqUserLoginField *request, int id) override {
        if (!request) {
            return -1;
        }
        std::string mode;
        {
            std::lock_guard<std::mutex> lock(state_->mutex);
            mode = state_->private_resume;
        }
        return queue(*state_, id, "LOGIN", {field(request->BrokerID), field(request->UserID), mode});
    }

    int ReqSettlementInfoConfirm(CThostFtdcSettlementInfoConfirmField *request, int id) override {
        return request ? queue(*state_, id, "SETTLE", {field(request->BrokerID), field(request->InvestorID)}) : -1;
    }

    int ReqQryTradingAccount(CThostFtdcQryTradingAccountField *request, int id) override {
        if (!request) {
            return -1;
        }
        std::string investor = field(request->InvestorID);
        if (investor.empty()) {
            investor = field(request->AccountID);
        }
        return queue(*state_, id, "ACCOUNT", {field(request->BrokerID), investor});
    }

    int ReqQryInvestorPosition(CThostFtdcQryInvestorPositionField *request, int id) override {
        return request ? queue(*state_, id, "POSITIONS", {field(request->BrokerID), field(request->InvestorID),
            field(request->InstrumentID), field(request->ExchangeID)}) : -1;
    }

    int ReqQryOrder(CThostFtdcQryOrderField *request, int id) override {
        return request ? queue(*state_, id, "ORDERS", {field(request->BrokerID), field(request->InvestorID),
            field(request->InstrumentID), field(request->ExchangeID), field(request->OrderSysID),
            field(request->InsertTimeStart), field(request->InsertTimeEnd)}) : -1;
    }

    int ReqQryTrade(CThostFtdcQryTradeField *request, int id) override {
        return request ? queue(*state_, id, "TRADES", {field(request->BrokerID), field(request->InvestorID),
            field(request->InstrumentID), field(request->ExchangeID), field(request->TradeID),
            field(request->TradeTimeStart), field(request->TradeTimeEnd)}) : -1;
    }

    int ReqQryInstrument(CThostFtdcQryInstrumentField *request, int id) override {
        return request ? queue(*state_, id, "INSTRUMENT", {field(request->InstrumentID),
            field(request->ExchangeID), field(request->ExchangeInstID), field(request->ProductID)}) : -1;
    }

    int ReqQryDepthMarketData(CThostFtdcQryDepthMarketDataField *request, int id) override {
        return request ? queue(*state_, id, "DEPTH", {field(request->InstrumentID),
            field(request->ExchangeID)}) : -1;
    }

    int ReqOrderInsert(CThostFtdcInputOrderField *request, int id) override {
        if (!request || !std::isfinite(request->LimitPrice) || !std::isfinite(request->StopPrice)) {
            return -1;
        }
        // Reject CTP-only flags not represented on the wire; all other order rules live on the server.
        if ((request->CombHedgeFlag[0] != 0 && request->CombHedgeFlag[0] != THOST_FTDC_HF_Speculation) ||
            std::any_of(request->CombHedgeFlag + 1, request->CombHedgeFlag + sizeof(request->CombHedgeFlag),
                        [](char flag) { return flag != 0; }) ||
            std::any_of(request->CombOffsetFlag + 1, request->CombOffsetFlag + sizeof(request->CombOffsetFlag),
                        [](char flag) { return flag != 0; }) ||
            request->UserForceClose || request->IsAutoSuspend ||
            (request->ForceCloseReason != 0 && request->ForceCloseReason != THOST_FTDC_FCC_NotForceClose)) {
            return -1;
        }
        const char price_type = request->OrderPriceType ? request->OrderPriceType : THOST_FTDC_OPT_LimitPrice;
        const char tif = request->TimeCondition ? request->TimeCondition : THOST_FTDC_TC_GFD;
        const char volume = request->VolumeCondition ? request->VolumeCondition : THOST_FTDC_VC_AV;
        const char condition = request->ContingentCondition ? request->ContingentCondition : THOST_FTDC_CC_Immediately;
        const auto ref = field(request->OrderRef);
        return queue(*state_, id, "INSERT", {field(request->InstrumentID), ref,
            char_field(request->Direction), char_field(request->CombOffsetFlag[0]),
            price_text(request->LimitPrice), std::to_string(request->VolumeTotalOriginal),
            char_field(price_type), char_field(tif), char_field(volume),
            char_field(condition), price_text(request->StopPrice)}, ref, *request, std::nullopt);
    }

    int ReqOrderAction(CThostFtdcInputOrderActionField *request, int id) override {
        if (!request || (request->ActionFlag != 0 && request->ActionFlag != THOST_FTDC_AF_Delete)) {
            return -1;
        }
        const auto ref = field(request->OrderRef);
        const auto front = std::to_string(request->FrontID);
        const auto session_str = std::to_string(request->SessionID);
        const std::string dedup = ref.empty() ? std::string{} : (front + ":" + session_str + ":" + ref);
        return queue(*state_, id, "CANCEL", {front, session_str, ref, field(request->ExchangeID),
            field(request->OrderSysID)}, dedup, std::nullopt, *request);
    }

private:
    std::shared_ptr<State> state_ = std::make_shared<State>();
    std::thread worker_;
};

}  // namespace
}  // namespace paperctp

#if defined(PAPERCTP_MAC_SDK)
CThostFtdcTraderApi *CThostFtdcTraderApi::CreateFtdcTraderApi(const char *, bool) {
    return new paperctp::Trader;
}

const char *CThostFtdcTraderApi::GetApiVersion() { return "6.7.13-paperctp"; }
#elif defined(PAPERCTP_LINUX_SDK)
CThostFtdcTraderApi *CThostFtdcTraderApi::CreateFtdcTraderApi(const char *) {
    return new paperctp::Trader;
}

const char *CThostFtdcTraderApi::GetApiVersion() { return "6.7.10-paperctp"; }
#endif
