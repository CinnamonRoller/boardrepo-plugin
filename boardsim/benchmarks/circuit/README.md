# Circuit benchmarks

Run by `tests/test_circuit.py` (`python -m pytest tests/test_circuit.py`; the two `*_full`
tests are marked `slow`, all need ngspice).  Verification tiers per `docs/DESIGN.md`.

## Tier 1 - analytic (in `tests/test_circuit.py`, no data files)

| case | exact answer | tolerance |
|---|---|---|
| resistive divider (netlist and Board) | V = Vin R2/(R1+R2) | 1e-6 |
| RC step, RL step, series-RLC step (underdamped) | closed-form v(t) / i(t) | 0.5 % of full scale |
| RC AC, series-RLC AC | H(jw), magnitude and phase | 0.5 % |
| Shockley diode + resistor | V = n Vt ln(I/Is + 1) at the loop current | 0.5 % |
| MOSFET conduction loss and Rds(on)(T) | I^2 Rds (1 + tc (T - 25)) | 1 % |
| linear regulator | (Vin - Vout) Iout + Vin Iq; Iin = Iout + Iq | 0.1 % |
| buck regulator | Pout (1/eta - 1) + Vin Iq; Pin = Pout/eta + Vin Iq | 0.1 % |

All pass within the stated tolerances.  Power and Circuit agree on `benchmarks/power/example_board.json`
(<= 0.2 % per part, see `benchmarks/power/README.md`).

## Tier 2 - other simulators' published regression outputs

Our runner (`boardsim.spice.runner.run_netlist`, raw-file path) is run on the stored netlists and
compared with the stored gold output by `boardsim.spice.reference`.  Metric per printed column:
`max|ours - gold| / full_scale`, `full_scale = max(peak-to-peak, max|gold|, 1e-9)`; our vectors are
interpolated onto the gold sweep/time points.  Tolerances: DC/AC 0.2 % (Xyce 0.5 %), transient 2 %.
`tools/build_reference_subsets.py` regenerates everything from fresh upstream clones.

### `ngspice42/` - ngspice's own `tests/` directory, tag `ngspice-42` (commit 902a62d)

Gold = the `.out` files of that tag (ngspice stdout with `.print` tables); we run ngspice 42.
Licence: Modified BSD (`ngspice42/COPYING.ngspice`).

* 107 netlists have a `.out`.  **49 comparable: 42 pass (86 %), 7 fail.**
* 58 excluded: 43 use a `.control` script (output is script printout, not `.print` tables),
  8 have no `.print` table in the gold, 7 print only pole/zero, sensitivity or noise-spectrum
  quantities that we do not compare.
* The 7 failures (`bsim3soipd/t4`, `general/schmitt`, `hfet/inverter`, `mos6/simpleinv`,
  `resistance/res_array`, `transmission/cpl3_4_line`, `transmission/txl2_3_line`) are cases where
  the *installed* ngspice-42's own printed tables (`ngspice -b`, parsed with the same code) already
  differ from the tag's `.out` (different row counts or values, i.e. stale or platform-dependent
  gold: sharp switching edges, 1e-15 V noise floor in `simpleinv`).  They are not runner/parser
  discrepancies, so they stay in the table as failures rather than being hidden.

### `xyce/` - curated subset of Xyce_Regression (commit 480cd7a)

Gold = the `OutputData/<DIR>/<name>.cir.prn` files; the Xyce netlist is translated to ngspice
syntax by `reference.xyce_to_ngspice` (strips Xyce-only cards, `.options device temp=` -> `.options
temp=`, "1A" amps suffix, `.tran` step limits) and run through ngspice-42.  Cross-simulator
comparison, so some differences are real model/semantics differences, not bugs.

Selection (fixed before looking at results): netlist translatable and runnable; `.prn` < 150 kB;
**one case per Xyce test directory** (first alphabetically) -> **73 circuits: 51 pass (70 %),
22 fail**.  The whole pool, for context (746 netlists with a gold `.prn`): 283 excluded by the
translator, 157 not runnable in ngspice (Xyce-specific models/syntax), 200 comparable of which
167 pass (83 %) and 33 fail.

Exclusion reasons (counts over the pool; `xyce/manifest.json` has the list):
external `.include`/`.lib` files not stored (146), Xyce Y-devices (61), `.step` sweeps (47),
`.global_param` (9), `.measure` (8), `.dc dec/list`, `.ic`/`.nodeset` (semantics differ), UQ/PCE,
`.preprocess`; ngspice runtime errors: "effective channel length less than zero"
(model-parameter differences), unknown Xyce model parameters/functions (`if()`), singular matrices.

Failure classes in the 22 (all stay listed in the manifest; not individually root-caused):
initial-condition semantics (`INIT_CONDS`, `MINDUCTORS`, `MULTIPLICITY_FACTOR`, `TEMPCAP`),
behavioural-source function differences (`ABM`, `ABM_LOG`, `POLYG`), Xyce-only compact models or
model defaults (`MEXTRAM`, `PSP102`, `EKV26`, `JUNCAP200`, `DIODE_CMC`, `MOS6`), sharp-edge transients
sensitive to time stepping (`COMPARATOR`, `ONESHOT`, `INVERT1`, `BUG_458`), source/lead-current
conventions (`VPWL`, `SUBCKT`).  Small errors (< 10 %) in `DIODE_CMC`, `JUNCAP200`,
`PARAM_REFACTOR`, `TRANSLINE` are model-card differences.

**Licence flag:** Xyce_Regression is GPLv3 (Sandia / NTESS).  The stored netlists and `.prn` files
under `xyce/` stay GPLv3 and are only used as test *data* (never imported or linked, not part of the
installed package).  If boardsim is distributed under a non-GPL licence, `xyce/` must remain a
clearly separate, GPLv3-labelled directory (see `xyce/NOTICE.md`) or be fetched at test time instead
of vendored.  Decision for the project owner.
