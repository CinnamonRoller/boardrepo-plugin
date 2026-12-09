# Circuit simulation - notes

Files: `src/boardsim/sims/circuit.py`, `src/boardsim/spice/{runner,raw,netlist,models,parts,reference}.py`,
`tests/test_circuit.py`, `benchmarks/circuit/` (README, `ngspice42/`, `xyce/`, `tools/`).

## What it answers
Node voltages, branch currents and per-part dissipation of the board's schematic, via ngspice.
`run(board, load, options)` -> `SimResult(sim="circuit")`; `data["net_voltages_v"]`,
`["branch_currents_a"]`, `["dissipation_w"]` (feeds Heat), `["supply_power_w"]`, `["totals"]`,
`["unmodelled"]`, `["netlist"]`.  Public low-level API: `boardsim.sims.circuit.run_netlist(text,
analysis=None)` (any SPICE deck, returns raw vectors), `build_netlist`, and `boardsim.spice.reference`.

## Method
* **Runner** (`spice/runner.py`): `ngspice -b -r out.raw` in a private temp dir (no stray
  `.spiceinit`), subprocess timeout (default 120 s), version string captured
  (`engine["ngspice"]`), `BOARDSIM_NGSPICE` overrides the executable.  Missing ngspice ->
  `ok=False` with a clear summary, never an exception.  Fatal messages in stdout/stderr are turned
  into `error`; non-fatal ones become info findings.
* **Raw parser** (`spice/raw.py`): ASCII and binary, real and complex plots (several plots per
  file), into numpy.  Used for everything (also for the reference comparisons), so the parser is
  exercised by the benchmarks.
* **Netlist** (`spice/netlist.py`): nets -> nodes (GND/0 and supply ground nets -> node 0; others
  sanitised `n_<name>`); `rshunt` 1e12 ohm on every node so floating nets solve.
  R/C/L from `resistance_ohm`/`capacitance_f`/`inductance_h` or the value text; fuse ->
  `resistance_ohm` (default 10 mOhm).  Diode/LED/BJT/MOSFET use `spice_model` (text or path) /
  `spice_subckt` when given, else the generic models in `spice/models.py` (small-signal Si diode;
  LED/diode with `vf_v`: Shockley N=1/2 fitted so V(I_test)=vf_v; generic BJTs).  MOSFET default:
  ideal switch (Rds(on)(Tj) on, 1 GOhm off) plus body diode; `mosfet_model="level1"` option.
  Regulators are behavioural sources: linear Vout = min(vout_v, Vin - dropout_v), Iin = Iout + Iq;
  buck Vout fixed, Pin = Pout/eta + Vin Iq.  ICs/MCUs with `current_a`/`quiescent_a`/`power_w`
  become current sinks.  Supplies -> V sources; loads -> I / R / constant-power sources.
  Active devices get 0 V ammeters so dissipation is exactly sum(V_pin * I_into_pin).
* **Rds(on)(T)** = `rds_on_ohm * (1 + rds_on_tc * (Tj - 25))`; default `rds_on_tc` = +0.005 /degC
  (+0.5 %/degC, typical of Si power MOSFETs, i.e. x1.4 at 105 degC); Tj =
  `load.temperatures_c[ref]`, else ambient.  This is the hook for the Heat <-> Circuit iteration.
* **Analyses**: `op` (default), `dc` sweep (`options["dc"]`), `tran` (`options["tran"]`); `idle`
  mode (`options["mode"]="idle"`).  Transient dissipation is time-averaged.
* **Never silently dropped**: every part that cannot be modelled (unknown kind with unusable pins,
  missing model, ...) is in `data["unmodelled"]` and raises a warning finding naming it.
* Limits: findings for parts above `power_rating_w`, `current_rating_a`, rough `Ta + P*thetaJA >
  tj_max_c` (shared with Power).

## Verification (details and pass rates: `benchmarks/circuit/README.md`)
1. Analytic: divider, RC/RL/RLC step and AC, Shockley diode, MOSFET conduction + Rds(T), linear and
   buck loss - all within 0.5 % (mostly < 0.1 %).
2. Reference simulators, each stored subset replayed by `pytest` (sample in the default run, all
   cases with `-m slow`):
   * ngspice-42's own regression circuits vs the `.out` from the `ngspice-42` tag: 49 comparable,
     **42 pass (86 %)**, 7 fail (the installed ngspice-42 itself disagrees with the tag's gold on
     those, so they are gold drift, not our runner), 58 excluded (43 `.control` scripts, 8 no
     `.print`, 7 pole-zero/sensitivity/noise-only).
   * Xyce_Regression: curated 73 circuits (one per test directory, rule fixed in advance): **51 pass
     (70 %)**, 22 fail; over the full runnable pool 167/200 (83 %).  Exclusions and reasons are
     tabulated in the README (includes, Y-devices, `.step`, `.global_param`, `.measure`, ...).
   Earlier in this work gold files were taken from ngspice HEAD, which disagreed with ngspice 42 at
   the 1e-3 level; the stored gold is now strictly the `ngspice-42` tag.
3. Power equals Circuit on `benchmarks/power/example_board.json` to 0.2 %.

## Decisions
* Xyce netlists are translated to ngspice and compared with Xyce's gold: this tests our runner and
  parser against an independent simulator, but cross-simulator semantics (initial conditions, ABM
  functions, compact-model defaults) make a 100 % pass rate impossible; failures are kept visible.
* Selecting one case per Xyce directory (not "everything that passes") avoids cherry-picking.
* Error metric is relative to full scale with a 1e-9 absolute floor so 1e-15 V numerical noise does
  not dominate (`mos6/simpleinv` still fails on this: gold is stale there).
* The ngspice stdout (`.out`) is used as gold because it is what the project publishes for its
  regression suite; our comparison is not bit-exact and is not meant to be.

## Licensing
* ngspice tests: Modified BSD (`benchmarks/circuit/ngspice42/COPYING.ngspice`); fine to vendor.
* **Xyce_Regression: GPLv3** (Sandia/NTESS).  Vendoring 73 netlists + `.prn` files into this
  repository means those files carry GPLv3 obligations (keep the notice `xyce/NOTICE.md`, stay
  unmodified and separable).  They are data only: no Xyce code is imported or linked, and they are
  not in the installed package.  If boardsim itself is released under a licence that is not
  GPL-compatible, either keep `xyce/` clearly segregated as GPLv3-licensed data or have the test
  fetch it from GitHub instead.  This is a legal question for the project owner; I did not resolve it.

## Limitations
* Regulators are ideal behavioural sources: no ripple, loop dynamics, current limit or thermal
  shutdown; efficiency is a single number (no curve).
* Generic device models are generic: results are only as good as `rds_on_ohm`, `vf_v`, ...  Use
  `spice_model` for anything that matters.  Expect +/-10-20 % on losses.
* MOSFET switching is not simulated by default (switch model): switching loss comes from Power's
  `switching` option or a transient with a real model.
* No noise / pole-zero / sensitivity analyses on boards (the runner can run them on raw decks).
* Ground-net detection is by name (`GND`, `0`, `AGND`, ...) plus `Supply.ground_net`.
* Not covered by the reference tiers: AC/noise on real boards, BSIM4/PSP models (Xyce versions
  differ), `.control` scripted regression tests.
* ngspice 42 only was exercised; other versions may shift the 1e-6 level and the regression gold.
