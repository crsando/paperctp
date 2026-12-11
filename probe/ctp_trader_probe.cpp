#include <ThostFtdcTraderApi.h>

#include <atomic>
#include <charconv>
#include <chrono>
#include <csignal>
#include <cstdio>
#include <cstring>
#include <stdlib.h>
#include <unistd.h>
#include <filesystem>
#include <memory>
#include <string>
#include <string_view>
#include <thread>

namespace {

constexpr std::string_view front_prefix = "tcp://127.0.0.1:";
constexpr int auth_request_id = 1;
volatile std::sig_atomic_t interrupted = 0;

void stop(int signal) {
    interrupted = signal;
}

bool parse_positive(std::string_view text, int maximum, int& value) {
    if (text.empty() || text.front() < '1' || text.front() > '9') {
        return false;
    }
    const auto end = text.data() + text.size();
    const auto result = std::from_chars(text.data(), end, value);
    return result.ec == std::errc{} && result.ptr == end && value <= maximum;
}

void usage(FILE* out, const char* program) {
    std::fprintf(out,
                 "Usage: %s tcp://127.0.0.1:PORT [--auth] [--timeout SECONDS]"
#ifdef PAPERCTP_CTP_PRODUCTION_OPTION
                 " [--production | --evaluation]"
#endif
                 "\n"
                 "  --auth     Send one ReqAuthenticate with fixed synthetic fields.\n"
                 "  --timeout  Observe callbacks for 1-60 seconds (default 5).\n",
                 program);
#ifdef PAPERCTP_CTP_PRODUCTION_OPTION
    std::fputs("  macOS SDK 6.7.13 defaults to --production.\n", out);
#else
    std::fputs("  Linux SDK 6.7.10 has no production-mode switch.\n", out);
#endif
}

class FlowDirectory {
public:
    FlowDirectory() : path_(PAPERCTP_PROJECT_DIR "/.ctp-probe-flow.XXXXXX") {
        if (mkdtemp(path_.data()) == nullptr) {
            std::perror("mkdtemp");
            path_.clear();
        } else {
            path_ += '/';
        }
    }

    ~FlowDirectory() {
        if (!path_.empty()) {
            std::error_code error;
            std::filesystem::remove_all(path_, error);
            if (error) {
                std::fprintf(stderr, "Flow cleanup failed for %s (%s)\n",
                             path_.c_str(), error.message().c_str());
            }
        }
    }

    const std::string& path() const { return path_; }

private:
    std::string path_;
};

class TraderSpi final : public CThostFtdcTraderSpi {
public:
    explicit TraderSpi(bool authenticate) : authenticate_(authenticate) {}

    void attach(CThostFtdcTraderApi* api) { api_ = api; }

    void OnFrontConnected() override {
        std::puts("OnFrontConnected");
        connected_ = true;
        if (authenticate_ && !auth_sent_.exchange(true)) {
            CThostFtdcReqAuthenticateField request{};
            std::strcpy(request.BrokerID, "0000");
            std::strcpy(request.UserID, "paper_probe");
            std::strcpy(request.UserProductInfo, "paperctp");
            std::strcpy(request.AuthCode, "paper_auth");
            std::strcpy(request.AppID, "paper_probe");
            const int result = api_->ReqAuthenticate(&request, auth_request_id);
            std::printf("ReqAuthenticate request_id=%d return=%d\n", auth_request_id, result);
        }
    }

    void OnFrontDisconnected(int reason) override {
        std::printf("OnFrontDisconnected reason=0x%x\n", static_cast<unsigned int>(reason));
    }

    void OnRspError(CThostFtdcRspInfoField* info, int request_id, bool is_last) override {
        std::printf("OnRspError request_id=%d last=%d error_id=%d\n",
                    request_id, is_last, info ? info->ErrorID : 0);
    }

    void OnRspAuthenticate(CThostFtdcRspAuthenticateField*, CThostFtdcRspInfoField* info,
                           int request_id, bool is_last) override {
        const int error = info ? info->ErrorID : 0;
        std::printf("OnRspAuthenticate request_id=%d last=%d error_id=%d\n",
                    request_id, is_last, error);
        if (request_id == auth_request_id && is_last) {
            auth_succeeded_ = error == 0;
        }
    }

    bool succeeded() const { return authenticate_ ? auth_succeeded_.load() : connected_.load(); }

private:
    CThostFtdcTraderApi* api_ = nullptr;
    const bool authenticate_;
    std::atomic<bool> connected_{false};
    std::atomic<bool> auth_sent_{false};
    std::atomic<bool> auth_succeeded_{false};
};

}  // namespace

int main(int argc, char** argv) {
    if (argc == 2 && std::string_view(argv[1]) == "--help") {
        usage(stdout, argv[0]);
        return 0;
    }
    std::string front = argc > 1 ? argv[1] : "";
    int port = 0;
    if (front.compare(0, front_prefix.size(), front_prefix) != 0 ||
        !parse_positive(std::string_view(front).substr(front_prefix.size()), 65535, port)) {
        std::fputs("Front must be tcp://127.0.0.1:PORT with a port from 1 to 65535.\n", stderr);
        usage(stderr, argv[0]);
        return 2;
    }

    bool authenticate = false;
    int timeout = 5;
#ifdef PAPERCTP_CTP_PRODUCTION_OPTION
    bool production = true;
#endif
    for (int i = 2; i < argc; ++i) {
        const std::string_view flag = argv[i];
        if (flag == "--auth") {
            authenticate = true;
        } else if (flag == "--timeout" && i + 1 < argc && parse_positive(argv[i + 1], 60, timeout)) {
            ++i;
#ifdef PAPERCTP_CTP_PRODUCTION_OPTION
        } else if (flag == "--production" || flag == "--evaluation") {
            production = flag == "--production";
#endif
        } else {
            usage(stderr, argv[0]);
            return 2;
        }
    }

    std::setvbuf(stdout, nullptr, _IOLBF, 0);
    std::signal(SIGINT, stop);
    std::signal(SIGTERM, stop);
    FlowDirectory flow;
    if (flow.path().empty()) {
        return 2;
    }
    TraderSpi spi(authenticate);
#ifdef PAPERCTP_CTP_PRODUCTION_OPTION
    auto* instance = CThostFtdcTraderApi::CreateFtdcTraderApi(flow.path().c_str(), production);
    const char* mode = production ? "production" : "evaluation";
#else
    auto* instance = CThostFtdcTraderApi::CreateFtdcTraderApi(flow.path().c_str());
    const char* mode = "sdk-default";
#endif
    const auto release = [](CThostFtdcTraderApi* api) { api->Release(); };
    std::unique_ptr<CThostFtdcTraderApi, decltype(release)> api(instance, release);
    if (!api) {
        std::fputs("CreateFtdcTraderApi failed.\n", stderr);
        return 2;
    }
    std::printf("CTP Trader SDK %s mode=%s front=%s timeout=%ds auth=%s\n",
                api->GetApiVersion(), mode, front.c_str(), timeout, authenticate ? "on" : "off");
    spi.attach(api.get());
    api->RegisterSpi(&spi);
    api->RegisterFront(front.data());
    api->Init();

    const auto deadline = std::chrono::steady_clock::now() + std::chrono::seconds(timeout);
    while (!interrupted && std::chrono::steady_clock::now() < deadline) {
        std::this_thread::sleep_for(std::chrono::milliseconds(50));
    }
    api.reset();
    if (interrupted) {
        return 128 + interrupted;
    }
    if (!spi.succeeded()) {
        std::fprintf(stderr, "Observation ended without %s.\n",
                     authenticate ? "a successful OnRspAuthenticate" : "OnFrontConnected");
        return 1;
    }
    return 0;
}
