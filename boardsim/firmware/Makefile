# Build the boardsim example firmware for each supported target.
#   make            -> build/vbus_stm32g0.elf build/vbus_stm32g4.elf
#   make R_TOP_OHM=47000 R_BOT_OHM=4700   (override divider)
#   make EXTRA_DEFS=-DFAULT_TEST BUILD=build-fault   (firmware that hard-faults after the banner)
CC      := arm-none-eabi-gcc
BUILD   := build
SRCS    := src/startup.c src/main.c
R_TOP_OHM ?= 100000u
R_BOT_OHM ?= 10000u
VREF_MV   ?= 3300u
N_SAMPLES ?= 3
DEFS    := -DR_TOP_OHM=$(R_TOP_OHM) -DR_BOT_OHM=$(R_BOT_OHM) -DVREF_MV=$(VREF_MV) -DN_SAMPLES=$(N_SAMPLES) $(EXTRA_DEFS)
CFLAGS  := -Os -g -Wall -Wextra -ffreestanding -ffunction-sections -fdata-sections -mthumb $(DEFS)
LDFLAGS := -nostdlib -nostartfiles -Wl,--gc-sections -Lld -lgcc

all: $(BUILD)/vbus_stm32g0.elf $(BUILD)/vbus_stm32g4.elf

$(BUILD)/vbus_stm32g0.elf: $(SRCS) src/chip.h ld/stm32g0.ld ld/sections.ld | $(BUILD)
	$(CC) $(CFLAGS) -mcpu=cortex-m0plus -DCHIP_STM32G0 $(SRCS) -Tld/stm32g0.ld $(LDFLAGS) -o $@

$(BUILD)/vbus_stm32g4.elf: $(SRCS) src/chip.h ld/stm32g4.ld ld/sections.ld | $(BUILD)
	$(CC) $(CFLAGS) -mcpu=cortex-m4 -DCHIP_STM32G4 $(SRCS) -Tld/stm32g4.ld $(LDFLAGS) -o $@

$(BUILD):
	mkdir -p $@

clean:
	rm -rf $(BUILD)

.PHONY: all clean
