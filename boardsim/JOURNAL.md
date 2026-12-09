# boardsim journal

## ✅ Status (end of Dec 9 run) — read this first

The full suite described in VISION.md is built: six simulations, KiCad import, coupled
runner, CLI, MCP server, Dockerfile, benchmark scoreboard. Fast tests: 252+ pass. Scoreboard:
`benchmarks/RESULTS.md` (regenerate with `python -m boardsim.benchmarks_report --fast`).

| Simulation | Benchmark cases | Pass | Typical error vs known answer |
|---|---|---|---|
| Power | 13 | 100% | < 0.1% |
| Circuit | 26 + reference suites | 100% | ~0%; ngspice suite 42/49, Xyce subset 51/73 |
| Copper | 14 | 100% | 0.4% (worst 2.6%) |
| Heat | 14 | 100% | 0.06% hand-calculated; **−14% vs datasheet θJA** (known bias) |
| Firmware | 10 | 100% | exact (0 ADC steps) |
| Case | 21 | 100% | 0.06% hand-calculated; 4.6% vs published curves |
| **Whole board vs TI lab measurements** | 21 | **33%** | **median 38% low, worst 60% low** |

**The headline for you:** each simulation is accurate against known answers, but the
end-to-end prediction on real TI motor-driver boards reads **too cool**: temperature rise
2–60% low (median 38%), total board loss 40–59% low. Main reasons, in order:
1. **Missing losses.** We model conduction loss well, but the boards also lose power to
   switching, dead-time body-diode conduction, gate drive and shunts; TI's reports don't
   split these out. Putting all the missing loss on the FETs over-predicts by 28–100%, so the
   truth is in between. This is the biggest lever.
2. Ambient temperature undocumented for three of the four boards (assumed 25 °C).
3. Heat's known ~14% low bias.
**Next step I'd take:** add a proper switching / dead-time loss model to Power (datasheet
Qg, Qrr, tr/tf, dead time), then re-run the TI comparison.

**Other things to look at:** Docker image never built here (no daemon); Heat is slow on real
boards at fine grids (70×70 mm at 1.0 mm cells ≈ 8 min vs 12 s at 1.5 mm — needs profiling);
Power has no clean way to add a fixed extra loss to a MOSFET; Renode's own test suite needs
`dl.antmicro.com` allowed; squash `board-sim` before any upstream pull request.

## Decisions

- **Third-party test data is downloaded, not committed, when its licence doesn't fit MIT.**
  Xyce's regression circuits are GPLv3 (and the subagent had vendored them without the GPL
  text); TI's layouts aren't redistributable. Both now come from pinned fetch scripts
  (`benchmarks/circuit/tools/fetch_xyce.py`, `benchmarks/system/tools/fetch_and_convert.sh`)
  and their tests skip when absent. ngspice's regression files are BSD and stay committed
  with their licence. **Look at:** some earlier work-in-progress commits on `board-sim` still
  contain the Xyce files; squash the branch when opening a pull request upstream.
- **Subagents run on Sonnet (your standing default).** The orchestrator stays on the session's
  model for review and design calls; all delegated build work uses Sonnet to save credits.
  (Before this, the first seven subagents ran on Opus.)
  Escalation rule: switch a subagent's task to Opus only after seeing it make mistakes the
  orchestrator wouldn't have made; log each escalation here with the reason.
- **No STM32G4 for now (your call).** Firmware emulation uses chips Renode already models
  (STM32G0 / F4). Matching Cuprio's exact demo is not a goal; G4 support is a later feature.

- **Where the code lives.** You asked for a separate repo; I can't create GitHub repositories
  from the cloud session, so it lives on branch `board-sim` of your fork
  `CinnamonRoller/boardrepo-plugin`, in its own `boardsim/` folder. `main` is untouched, so the
  plugin can still go upstream cleanly. Moving `boardsim/` into its own repo later is a
  `git subtree split` away. **Look at:** whether you want a real separate repo.
- **Python** for everything: numpy/scipy for our own solvers, subprocess wrappers for ngspice
  and Renode. Ports well to Modal (Python-native).
- **Our own solvers for copper and heat** rather than Elmer/OpenFOAM: a PCB is a thin layered
  plate, so a 2.5D finite-volume model (one grid per layer, coupled through the dielectric)
  is accurate and orders of magnitude faster than general 3D FEM. Elmer remains a possible
  cross-check.
- **No full CFD.** Convection uses published correlations (natural/forced convection from a
  plate), as VISION.md says.
- **Geometry in mm, everything else SI** (see `model.py` header) to match KiCad files.

## Discoveries

- Renode has no STM32G4 model (it has STM32G0, F4, F412, F429, nRF52840 among others). Cuprio's
  demo runs on an emulated STM32G474, so they wrote their own model or used something else.

## Limitations / open issues

- **Docker image never built.** The Docker daemon isn't running in the cloud session and
  starting it was blocked, so `Dockerfile` is untested. **Look at:** `docker build -t boardsim
  boardsim/` on your machine; that's the image Modal will use later.
- **MCP:** tested with the `mcp` 2.x SDK only (1.x code path written, not exercised).
- **Power vs Circuit:** differ ~6% on a 2 mW resistor once an LED warms (Power uses a fixed
  LED forward voltage, Circuit a temperature-dependent diode). Expected; tolerance loosened.
- **Circuit:** regulators are ideal behavioural sources; generic device models are only as
  good as the datasheet values given. 7 of 49 ngspice-42 reference cases fail — for the 5
  checked, the installed ngspice-42 disagrees with its own tag's reference output too
  (reference files likely regenerated after the release).
- **Firmware: Renode's own test suite can't run here.** All 32 selected Robot tests fail
  because they download firmware from `dl.antmicro.com`, which this environment's network
  blocks (HTTP 403). Our own ADC checks do pass, including reproducing Renode's published F072
  ADC test values (745/1489). **Look at:** allow `dl.antmicro.com` in the environment if you
  want Renode's own suite as a reference.
- **Firmware chips:** STM32G0 and F0 have working emulated ADCs. STM32F4 and nRF52840 run
  but Renode has no ADC model for them. The experimental STM32G4 file the first agent wrote
  works end-to-end and is kept, flagged `platform_approximate` (not verified against hardware).
- **Copper:** DC only; tilted (non-45°/90°) traces carry up to +2.4% resistance error at
  0.1 mm cells from grid staircasing (+1.2% at 0.05 mm). Via current ratings are rough.
- **Heat under-predicts JEDEC θJA by 9–17% (mean −14%).** Investigated (Sonnet): no single
  physical cause. One real fix (JESD51-7's internal planes are 74.2 mm squares, not
  full-board) moved it +0.9 points. Each other candidate (test-box airflow, emissivity, board
  orientation, trace pattern, grid size) moves it only 0.2–2.4 points. The results are very
  sensitive to FR-4's through-plane conductivity and to the simple two-resistor package
  model (θJC + θJB), which published literature says is only good to roughly ±20–30% anyway.
  **My decision:** no fudge factor. Accept it as a known bias, state it in Heat's
  `uncertainty` text, and fix it properly later with better package models (e.g. DELPHI
  compact models) when we have measured data. **Look at:** in practice, add ~15% to
  predicted temperature *rise* for small packages until then.
- **Case:** vendor datasheet pages were blocked by the network, so material values
  (HDT, k, emissivity) are typical values from memory/search extracts, flagged "typical" in
  `materials.py`. **Look at:** check the plastics you actually print with against their TDS.
  No measured data exists for small 3D-printed boxes; validated against industrial cabinet
  curves instead. Bare aluminium enclosures can read hotter inside than PETG (poor emissivity)
  — physically real, but surprising; anodised/painted aluminium behaves as expected.
- **KiCad importer:** pad shapes are imported as bounding boxes (round/oval pads slightly
  over-sized for copper/heat). No netlist import yet. Details: `docs/notes/kicad.md`.
- **Bad data in real files:** all 183 vias on the RoyalBlue54L board have a 1e-5 mm drill.
  Imported as-is; copper/heat must treat tiny drills as missing data.

## Progress log

- Scoreboard + TI end-to-end done (Sonnet): `boardsim.benchmarks_report`, `benchmarks/
  RESULTS.md`, `benchmarks/system/run_system.py` + results. See Status above.
- Phase 2 done (Sonnet): coupled runner (`coupled.run_all`), CLI (`boardsim run/import/
  example-load`), MCP server, Dockerfile, README. 22 tests. I fixed the example board (all
  parts were stacked at (0,0) → ~1000 °C nonsense) and missing package data in built wheels.
  Whole fast suite: 252 passed (2.5 min).
- Circuit + Power done (Sonnet): 49 tests. Hand-calculated circuits within 0.5%; ngspice-42
  reference suite 42/49 pass (86%, 58 excluded, mostly `.control` scripts); Xyce curated
  subset 51/73 (70%), full runnable pool 167/200 (83%). Power budget = hand calculation
  within 0.5% and = Circuit within 0.2% per part.
- Copper done (Sonnet): 18 tests. Straight/parallel traces, via barrel, via-array split
  within 1%; L-corner 0.561 vs 0.559 squares; disc −0.6%; IPC-2221 matches published values.
  100×100 mm 4-layer at 0.2 mm in ~4 s on one core.
- Firmware done (Sonnet): 42 tests (~2.5 min). ADC sweep exact within 1 LSB; end-to-end
  board check passes; a wrong divider (200k vs 100k) is caught. Injected voltages are now
  clipped to 0..Vref (Renode wrapped over-range input).
- Heat done (Sonnet): 34 tests (21 fast, 13 slow ≈90 s). Hand-calculated cases 1e-9 to 3%,
  energy balance ≈1e-12, JEDEC θJA −10.5% to −17.6% vs datasheets. 100×100 mm 4-layer at
  0.5 mm ≈6 s; real KiCad boards 5–8 s.
- Resumed at 5 a.m. Eastern (scheduled). Same machine, nothing lost. Four Sonnet subagents
  finishing copper, heat, circuit/power and firmware from their partial files.
- Measured-board research done (`benchmarks/system/`, `docs/notes/system-benchmarks.md`):
  all six TI motor-driver layouts download without login and convert to KiCad; our importer
  reads all six. Missing: ambient temps for three designs, heat-sink details, per-part loss
  split, onsemi FET thermal data (onsemi.com blocked).
- Case (enclosure) done: thermal network board → internal air → walls → outside, vents,
  material limits. 29 tests; textbook examples within 1%, sealed-cabinet curves −10% to +5%
  (+30% if the board lies flat), wall heat flux −8% to +19%. Optional CAD box via cadquery
  (`pip install .[cad]`).
- KiCad importer done: KiCad 6–10 boards, schematic fields incl. SPICE fields, value parsing.
  78 tests pass on four real KiCad demo boards (2, 2, 4 and 8 layers). Added
  `Board.outline_holes` (board cut-outs) to the model.

- Set up branch, VISION.md, DESIGN.md (module contract), shared data model, pyproject.
