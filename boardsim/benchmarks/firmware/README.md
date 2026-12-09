# Firmware benchmarks

- `results_sweep_g0.json` - tier 1: injected ADC voltage vs. code printed by the firmware under
  Renode (STM32G071), expected `round(V/3.3*4095)`, tolerance +/-1 LSB (observed exact).
- `renode_adc_reference.json` - tier 2: Renode's own STM32F072b `Should Read ADC` values
  (source: Renode 1.15.3 `tests/platforms/STM32F072b.robot`), reproduced by `tests/test_firmware.py`.
- `robot_subset.json` - attempted run of Renode's Robot suites; blocked offline (see file).
Run: `python -m pytest tests/test_firmware.py -q`.
