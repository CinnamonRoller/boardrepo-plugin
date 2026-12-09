# Firmware (Renode) notes

## Setup
- `scripts/install_renode.sh` installs Renode 1.15.3 (portable dotnet) to `/opt/renode`, links
  `renode` / `renode-test`. `arm-none-eabi-gcc` + `make` build the example in `firmware/`
  (`make` -> `build/vbus_stm32g0.elf`, `vbus_stm32g4.elf`; build dir is git-ignored).
- `sims/firmware.py: run(board, load, options)`; runner and platform table in `boardsim/renode/`.
  Missing Renode -> `ok=False` ("Renode not found"); unsupported part -> `ok=False` with a finding.
- Tests: `python -m pytest tests/test_firmware.py -q` (Renode tests marked `needs_renode`, skipped
  when absent; ~3 min).

## Flow
MCU = `FirmwareSpec.mcu`, else a component's `params["mcu_part"]`. ELF = `elf`, or `make` in a temp
copy of `source_dir`. A generated `.resc` loads platform + ELF, sets ADC inputs from
`adc_pins` (MCU pin -> net -> `load.net_voltages_v`), attaches UARTs to files, runs `run_s`
emulated seconds, quits; headless with wall-clock timeout. Checks: `expect_uart`, fault/hang
(PC in fault handler, "FAULT" text, CPU abort), ADC code vs `round(V/Vref*4095)` +/-1 LSB,
printed `NAME=xx.xx V` vs circuit-predicted net voltage (divider found from the board).

## Part number -> Renode platform
| Part | Platform | ADC injection |
|---|---|---|
| STM32G0xx | stm32g0.repl | native (`adc SetDefaultValue mV ch`) - primary target |
| STM32F03x-F09x | stm32f072.repl | native, same model |
| STM32G4xx | boardsim `renode/stm32g4.repl` | experimental, see below |
| STM32F4xx (F412, F429, generic) | stm32f412/f429/f4.repl | none: reported "no ADC model" |
| nRF52840 | nrf52840.repl | none |
Anything else: reported unsupported.

## Decisions
- G0 is the main supported chip (native ADC model, no SVD download).
- Overrange inputs are clipped to 0..Vref before injection (Renode's model wraps) and warned.
- Vref assumed 3.3 V; ADC ideal (no offset/gain/noise/sampling-time effects).

## Verification
- Tier 1: sweep of 8 voltages, code exact vs ideal (+/-1 LSB allowed); printed VBUS = divider maths.
- Tier 2: Renode's STM32F072b "Should Read ADC" values (745 / 1489) reproduced.
- Renode's own Robot tests: attempted (F072b, F4 Discovery, unit tests): 0/32 pass, all failing
  on blocked `dl.antmicro.com` downloads (SVDs, binaries), so pass rate is not meaningful here;
  recorded in `benchmarks/firmware/robot_subset.json`. Re-run with network access.
- End-to-end: divider Board + MCU, voltage from `LoadCase.net_voltages_v`, mismatch (200k vs
  assumed 100k) detected as an error.

## STM32G4 situation
Renode 1.15.3 ships no STM32G4 platform or ADC model. The previous attempt (`stm32g4.repl` plus a
Python-peripheral ADC generated per run) works in tests (end-to-end passes, flagged
`platform_approximate`), but it is experimental: ADC register subset only, hand-written memory
map, no SVD. Proper support would need a real G4 platform (RCC/PWR/ADC/clock-tree models, DMA ADC
mode, calibration, oversampling) upstream or maintained here. Per decision, no further effort.

## Limitations
No analogue behaviour (source impedance, sampling time, noise), no DMA/interrupt-driven ADC on G4,
single supply Vref, F4/nRF ADC inputs unmodelled, emulated timing is not cycle-accurate.
