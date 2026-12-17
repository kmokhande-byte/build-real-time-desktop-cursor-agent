CXX ?= g++
CXXFLAGS ?= -std=c++20 -O2 -Wall -Wextra -Wpedantic -pthread
UNAME_S := $(shell uname -s)
ifeq ($(UNAME_S),Linux)
LDLIBS += -lX11 -lXext -ldl
endif
ifeq ($(OS),Windows_NT)
LDLIBS += -ld3d11 -ldxgi -lole32 -luuid
endif

BUILD := build
BIN := $(BUILD)/cursor-native
TEST_BIN := $(BUILD)/native_test
SRCS := src/main.cpp src/platform_x11.cpp src/platform_win32.cpp src/platform_stub.cpp

.PHONY: all test clean

all: $(BIN)

$(BIN): $(SRCS) src/json.hpp src/native.hpp
	mkdir -p $(BUILD)
	$(CXX) $(CXXFLAGS) $(SRCS) -o $(BIN) $(LDLIBS)

$(TEST_BIN): tests/native_test.cpp src/json.hpp src/native.hpp
	mkdir -p $(BUILD)
	$(CXX) $(CXXFLAGS) tests/native_test.cpp -o $(TEST_BIN)

test: $(TEST_BIN)
	$(TEST_BIN)

clean:
	rm -rf $(BUILD)
