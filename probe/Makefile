CXX ?= c++
CXXFLAGS ?= -O2 -Wall -Wextra
UNAME_S := $(shell uname -s)
UNAME_M := $(shell uname -m)

ifeq ($(UNAME_S):$(UNAME_M),Darwin:arm64)
CTP_SDK ?= ../../ctp.luajit/lib/ctp-6.7.13-macos
SDK_CPPFLAGS = -DPAPERCTP_CTP_PRODUCTION_OPTION -isystem "$(abspath $(CTP_SDK))"
SDK_CXXFLAGS = -arch arm64
SDK_LIBS = -F"$(abspath $(CTP_SDK))" -framework thosttraderapi_se -Wl,-rpath,"$(abspath $(CTP_SDK))"
SDK_DESCRIPTION = macOS arm64 CTP 6.7.13 framework (production or evaluation)
else ifeq ($(UNAME_S):$(UNAME_M),Linux:x86_64)
CTP_SDK ?= ../../ctp.luajit/lib/ctp-6.7.10
SDK_CPPFLAGS = -isystem "$(abspath $(CTP_SDK))"
SDK_LIBS = -L"$(abspath $(CTP_SDK))" -lthosttraderapi_se -Wl,-rpath,"$(abspath $(CTP_SDK))"
SDK_DESCRIPTION = Linux x86-64 CTP 6.7.10 shared library (SDK default mode)
endif

FLAGS_STAMP := .probe.flags
BUILD_SIGNATURE := $(CXX)|$(abspath $(CTP_SDK))|$(CPPFLAGS)|$(CXXFLAGS)|$(LDFLAGS)|$(LDLIBS)
ifeq ($(filter clean help,$(MAKECMDGOALS)),)
_FLAGS_SYNC := $(shell printf '%s\n' '$(BUILD_SIGNATURE)' > "$(FLAGS_STAMP).tmp" && if cmp -s "$(FLAGS_STAMP).tmp" "$(FLAGS_STAMP)"; then rm -f "$(FLAGS_STAMP).tmp"; else mv "$(FLAGS_STAMP).tmp" "$(FLAGS_STAMP)" && rm -f ctp_trader_probe; fi)
endif

.PHONY: all help clean
all: ctp_trader_probe

ctp_trader_probe: ctp_trader_probe.cpp $(FLAGS_STAMP) Makefile
	$(if $(SDK_DESCRIPTION),,$(error Unsupported platform $(UNAME_S)/$(UNAME_M); see make help))
	$(CXX) $(CPPFLAGS) $(SDK_CPPFLAGS) -DPAPERCTP_PROJECT_DIR='"$(CURDIR)"' $(CXXFLAGS) $(SDK_CXXFLAGS) -std=c++17 -pthread $< $(LDFLAGS) $(SDK_LIBS) $(LDLIBS) -o $@

help:
	@printf '%s\n' 'make                       Build ctp_trader_probe' \
	  'make CTP_SDK=/path/to/sdk    Override the vendor SDK directory' \
	  'make clean                  Remove the generated executable' \
	  'Supported SDKs              macOS arm64 CTP 6.7.13 and Linux x86-64 CTP 6.7.10' \
	  'Selected SDK                $(or $(SDK_DESCRIPTION),unsupported platform)' \
	  './ctp_trader_probe --help   Show probe arguments'

clean:
	$(RM) ctp_trader_probe $(FLAGS_STAMP) $(FLAGS_STAMP).tmp
