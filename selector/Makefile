# SPDX-License-Identifier: BSD-2-Clause-Patent
HOST_CC ?= cc
AARCH64_CC ?= clang
LLVM_BIN ?= /opt/homebrew/opt/llvm/bin
LLVM_OBJCOPY ?= $(shell command -v llvm-objcopy 2>/dev/null || printf '%s' "$(LLVM_BIN)/llvm-objcopy")
LLVM_OBJDUMP ?= $(shell command -v llvm-objdump 2>/dev/null || printf '%s' "$(LLVM_BIN)/llvm-objdump")
LLVM_NM ?= $(shell command -v llvm-nm 2>/dev/null || printf '%s' "$(LLVM_BIN)/llvm-nm")

HOST_CFLAGS := -std=c99 -O1 -g -Wall -Wextra -Werror -fsanitize=address,undefined -I.
TARGET_CFLAGS := --target=aarch64-none-elf -std=c11 -O2 -ffreestanding -fno-builtin \
	-fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables \
	-fno-pic -fno-pie -fno-jump-tables -fno-strict-aliasing \
	-fno-function-sections -fno-data-sections \
	-fno-zero-initialized-in-bss -mgeneral-regs-only -mstrict-align -mcmodel=tiny \
	-mbranch-protection=none -Wall -Wextra -Werror -c

BUILD := build
HEADERS := bootflag.h selector_fdt.h menu_logic.h menu_config.h selector_assets.h

.PHONY: all clean test

all: $(BUILD)/selector.bin

$(BUILD):
	mkdir -p $(BUILD)

$(BUILD)/selector.o: selector.c $(HEADERS) | $(BUILD)
	$(AARCH64_CC) $(TARGET_CFLAGS) selector.c -o $@
	@rel=$$($(LLVM_OBJDUMP) -r $@ | grep 'R_AARCH64' || true); \
	if [ -n "$$rel" ]; then echo "Unexpected relocations in $@:"; echo "$$rel"; exit 1; fi
	@texts=$$($(LLVM_OBJDUMP) -h $@ | grep -c ' \.text ' || true); \
	if [ "$$texts" != "1" ]; then echo "Expected exactly one .text section, got $$texts"; $(LLVM_OBJDUMP) -h $@; exit 1; fi
	@bad=$$($(LLVM_OBJDUMP) -h $@ | awk '$$2 ~ /^\./ && $$2 != ".text" && $$2 != ".strtab" && $$2 != ".symtab" && $$2 != ".shstrtab" && $$2 != ".comment" && $$2 != ".note.GNU-stack" && $$2 != ".llvm_addrsig" && $$3 !~ /^0+$$/ {print $$0}'); \
	if [ -n "$$bad" ]; then echo "Unexpected non-empty ELF sections:"; echo "$$bad"; exit 1; fi
	@start=$$($(LLVM_NM) -n $@ | awk '$$3 == "_start" { print $$1; exit }'); \
	if [ "$$start" != "0000000000000000" ]; then echo "_start must be at .text offset 0, got '$$start'"; exit 1; fi
	@if $(LLVM_OBJDUMP) -d $@ | grep -Eq '[[:space:]](ldr|str|ldp|stp)[[:space:]]+q|[[:space:]]v[0-9]+\.'; then \
		echo "Selector uses FP/SIMD instructions"; exit 1; fi

$(BUILD)/selector.bin: $(BUILD)/selector.o
	$(LLVM_OBJCOPY) -O binary --only-section=.text $< $@
	@size=$$(wc -c < $@ | tr -d ' '); \
	if [ "$$size" -le 8192 ] || [ "$$size" -gt 65536 ] || [ $$((size % 4)) -ne 0 ]; then \
		echo "Invalid selector size: $$size bytes (must be >8192, <=65536, multiple of 4)"; exit 1; fi; \
	grep -a -q 'PIANO-UEFI-SEL1' $@ || { echo "Missing PIANO-UEFI-SEL1 metadata"; exit 1; }; \
	echo "selector.bin: $$size bytes"

test: | $(BUILD)
	$(HOST_CC) $(HOST_CFLAGS) tests/test_bootflag.c -o $(BUILD)/test_bootflag
	./$(BUILD)/test_bootflag

clean:
	rm -rf $(BUILD)
