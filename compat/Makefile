CXX ?= c++
UV ?= uv
PYTHON ?= $(UV) run --project .. python
SDK_ROOT ?= ../../ctp.luajit/lib
BUILD ?= build
DEBUG ?= 0
SANITIZE ?= 0
MAC_SDK := $(SDK_ROOT)/ctp-6.7.13-macos
LINUX_SDK := $(SDK_ROOT)/ctp-6.7.10
FRAMEWORK := $(BUILD)/thosttraderapi_se.framework
FRAMEWORK_BINARY := $(FRAMEWORK)/Versions/A/thosttraderapi_se
FRAMEWORK_ID := @rpath/thosttraderapi_se.framework/Versions/A/thosttraderapi_se
LINUX_LIBRARY := $(BUILD)/libthosttraderapi_se.so
MAC_GEN := $(BUILD)/generated/mac
LINUX_GEN := $(BUILD)/generated/linux
COMMON := -std=c++17 -pthread -Wall -Wextra
ifeq ($(DEBUG),1)
COMMON += -O0 -g
else
COMMON += -O2
endif
ifeq ($(SANITIZE),1)
COMMON += -fsanitize=address,undefined -fno-omit-frame-pointer
endif
MAC_FLAGS := -arch arm64 -DPAPERCTP_MAC_SDK -isystem $(MAC_SDK) -I$(MAC_GEN)
LINUX_FLAGS := -DPAPERCTP_LINUX_SDK -isystem $(LINUX_SDK) -I$(LINUX_GEN)
SOURCES := src/trader.cpp
HOST := $(shell uname -s):$(shell uname -m)
PREFIX ?= /usr/local
DESTDIR ?=
INSTALL_DIR = $(DESTDIR)$(PREFIX)/lib/ctp.luajit/provider/paperctp
FLAGS_STAMP := $(BUILD)/.build-flags
BUILD_SIGNATURE := $(CXX)|$(CPPFLAGS)|$(COMMON)|$(CXXFLAGS)|$(LDFLAGS)|$(SDK_ROOT)
ifeq ($(filter clean uninstall help,$(MAKECMDGOALS)),)
_FLAGS_SYNC := $(shell mkdir -p "$(BUILD)" && printf '%s\n' '$(BUILD_SIGNATURE)' > "$(FLAGS_STAMP).tmp" && if cmp -s "$(FLAGS_STAMP).tmp" "$(FLAGS_STAMP)"; then rm -f "$(FLAGS_STAMP).tmp"; else mv "$(FLAGS_STAMP).tmp" "$(FLAGS_STAMP)" && rm -f "$(FRAMEWORK_BINARY)" "$(LINUX_LIBRARY)"; fi)
endif

.PHONY: all mac linux install uninstall syntax syntax-all syntax-mac syntax-linux clean
all: $(if $(filter Darwin:arm64,$(HOST)),mac,$(if $(filter Linux:x86_64,$(HOST)),linux))
	$(if $(filter Darwin:arm64 Linux:x86_64,$(HOST)),,$(error Unsupported platform $(HOST)))

mac: $(FRAMEWORK_BINARY)
linux: $(LINUX_LIBRARY)
syntax: $(if $(filter Darwin:arm64,$(HOST)),syntax-mac,$(if $(filter Linux:x86_64,$(HOST)),syntax-linux))
	$(if $(filter Darwin:arm64 Linux:x86_64,$(HOST)),,$(error Unsupported platform $(HOST)))
syntax-all: syntax-mac syntax-linux

install: all
	install -d -m 0755 "$(INSTALL_DIR)"
ifeq ($(HOST),Darwin:arm64)
	rm -rf "$(INSTALL_DIR)/thosttraderapi_se.framework"
	cp -R "$(FRAMEWORK)" "$(INSTALL_DIR)/"
	codesign -v "$(INSTALL_DIR)/thosttraderapi_se.framework/Versions/A/thosttraderapi_se"
else ifeq ($(HOST),Linux:x86_64)
	install -m 0755 "$(LINUX_LIBRARY)" "$(INSTALL_DIR)/"
endif

uninstall:
	rm -rf "$(INSTALL_DIR)"
	-rmdir "$(DESTDIR)$(PREFIX)/lib/ctp.luajit/provider" 2>/dev/null || true
	-rmdir "$(DESTDIR)$(PREFIX)/lib/ctp.luajit" 2>/dev/null || true

$(MAC_GEN)/autostub.h: $(MAC_SDK)/ThostFtdcTraderApi.h tools/gen_autostub.py
	mkdir -p $(@D)
	$(PYTHON) tools/gen_autostub.py --header "$<" --out "$@"

$(LINUX_GEN)/autostub.h: $(LINUX_SDK)/ThostFtdcTraderApi.h tools/gen_autostub.py
	mkdir -p $(@D)
	$(PYTHON) tools/gen_autostub.py --header "$<" --out "$@"

$(FRAMEWORK_BINARY): $(SOURCES) $(MAC_GEN)/autostub.h $(FLAGS_STAMP) Makefile
	mkdir -p $(@D)
	$(CXX) $(CPPFLAGS) $(COMMON) $(CXXFLAGS) $(MAC_FLAGS) -dynamiclib $(SOURCES) $(LDFLAGS) \
		-install_name $(FRAMEWORK_ID) -compatibility_version 1.0.0 -current_version 1.0.0 -o "$@"
	ln -sfn A $(FRAMEWORK)/Versions/Current
	ln -sfn Versions/Current/thosttraderapi_se $(FRAMEWORK)/thosttraderapi_se

$(LINUX_LIBRARY): $(SOURCES) $(LINUX_GEN)/autostub.h $(FLAGS_STAMP) Makefile
	mkdir -p $(@D)
	$(CXX) $(CPPFLAGS) $(COMMON) $(CXXFLAGS) $(LINUX_FLAGS) -m64 -fPIC -shared $(SOURCES) $(LDFLAGS) \
		-Wl,-soname,libthosttraderapi_se.so -o "$@"

syntax-mac: $(MAC_GEN)/autostub.h
	$(CXX) $(CPPFLAGS) $(COMMON) $(CXXFLAGS) $(MAC_FLAGS) -fsyntax-only $(SOURCES)

syntax-linux: $(LINUX_GEN)/autostub.h
	$(CXX) $(CPPFLAGS) $(COMMON) $(CXXFLAGS) $(LINUX_FLAGS) -fsyntax-only $(SOURCES)

clean:
	rm -rf "$(BUILD)"
