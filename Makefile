UV ?= uv
PYTHON ?= $(UV) run python
HOST := $(shell uname -s):$(shell uname -m)
DEFAULT_LIBDIR := $(if $(filter Darwin:arm64,$(HOST)),../ctp.luajit/build/ctp-6.7.13-macos,../ctp.luajit/build/ctp-6.7.10)
DEFAULT_TRADER := $(if $(filter Darwin:arm64,$(HOST)),compat/build/thosttraderapi_se.framework,compat/build/libthosttraderapi_se.so)
LIBDIR ?= $(DEFAULT_LIBDIR)
TRADER ?= $(DEFAULT_TRADER)

.PHONY: all build install uninstall sync test test-py test-compat test-probe syntax syntax-all clean help

all: build

sync:
	$(UV) sync

build:
	$(MAKE) -C compat

install:
	$(MAKE) -C compat install

uninstall:
	$(MAKE) -C compat uninstall

test: test-py syntax test-compat

test-py:
	$(PYTHON) -m unittest discover -s tests -v

test-compat: build
	$(PYTHON) tests/check_compat.py --libdir "$(LIBDIR)" --trader "$(TRADER)"

test-probe:
	$(PYTHON) -m unittest discover -s probe -v

syntax:
	$(MAKE) -C compat syntax

syntax-all:
	$(MAKE) -C compat syntax-all

clean:
	$(MAKE) -C compat clean
	$(MAKE) -C probe clean

help:
	@printf '%s\n' \
	  'make / make build        Build the compat Trader library' \
	  'make sync                Create or update the uv virtual environment' \
	  'make install             Install compat Trader to $$(PREFIX)/lib/ctp.luajit/provider/paperctp/' \
	  'make uninstall           Remove installed compat Trader library' \
	  'make test                Run Python unit tests, C++ syntax checks, and compat E2E tests' \
	  'make test-py             Run Python simulator unit tests only' \
	  'make test-compat         Run ctp.luajit compat integration tests' \
	  'make test-probe          Run archived vendor protocol probe unit tests' \
	  'make syntax              Syntax-check compat C++ for the host SDK header' \
	  'make syntax-all          Syntax-check compat C++ for both macOS and Linux SDK headers' \
	  'make clean               Remove build artifacts'
