# Power benchmarks

`example_board.json` + `example_load.json`: a 12 V board with a fuse (F1), a buck 12 V -> 5 V (U1),
a linear 5 V -> 3.3 V (U2), an MCU (U3), an LED + 1 k resistor, a MOSFET low-side switch (Q1,
Rds(on) 20 mOhm, Tj = 75 degC from the load case) with a 50 mOhm sense resistor (R2), a 2 A motor
load and a 10 ohm 5 V auxiliary load.

Verification (`tests/test_power.py`):

* per-part formulas against closed forms: I^2 R, I^2 Rds(on)(Tj) duty + 1/2 V I (tr + tf) f_sw,
  (Vin - Vout) Iout + Vin Iq, Pout (1/eta - 1) + Vin Iq, V I for ICs, LED Shockley V_f I, fixed
  power_w (tolerance 1e-6 to 5e-3 where an LED is solved numerically);
* **`hand_budget()` in the test file is the hand calculation for the whole board** (written
  independently from the code: solves the LED branch, rolls currents up the rails 3.3 V -> 5 V ->
  12 V, uses buck Pin = Pout/eta + Vin Iq, linear Iin = Iout + Iq); every part within 0.5 %.
  Full-load numbers: U1 0.310 W, U2 0.078 W, U3 0.099 W, Q1 0.100 W, R2 0.200 W, F1 0.051 W,
  R1 2.1 mW, D1 2.7 mW; input 26.99 W, losses 0.843 W.
* **Power equals Circuit (ngspice) for the same board**: every part within 0.2 % (or 0.1 mW) in
  full mode, and total input within 2 mW in idle mode (`test_power_equals_circuit_on_example_board`,
  `test_power_and_circuit_agree_on_example_board`).  The residual (e.g. F1 50.60 vs 50.62 mW) is
  Power ignoring the 0.02 V drop across the fuse when it computes downstream rail currents.
* idle vs full mode, over-limit findings, input immutability.

No reference-simulator or measured tier exists for the analytic budget itself; Circuit is its
cross-check, and the Circuit benchmarks (`benchmarks/circuit/`) cover the SPICE side.
