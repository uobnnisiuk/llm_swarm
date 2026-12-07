CC ?= gcc
CFLAGS := -O2 -Wall -Wextra -Werror -std=c11 \
          -fstack-protector-strong -D_FORTIFY_SOURCE=2 \
          -fPIE -fno-omit-frame-pointer
LDFLAGS := -pie -Wl,-z,relro,-z,now,-z,noexecstack

BUILD_DIR := ../build
TARGET := $(BUILD_DIR)/neon-sandbox-launcher
SHA_FILE := $(BUILD_DIR)/neon-sandbox-launcher.sha256

.PHONY: all clean

all: $(TARGET) $(SHA_FILE)

$(BUILD_DIR):
	mkdir -p $(BUILD_DIR)

$(TARGET): neon_sandbox_launcher.c | $(BUILD_DIR)
	$(CC) $(CFLAGS) -o $@ $< $(LDFLAGS)

$(SHA_FILE): $(TARGET)
	(cd .. && sha256sum build/neon-sandbox-launcher > build/neon-sandbox-launcher.sha256)

clean:
	rm -f $(TARGET) $(SHA_FILE)
