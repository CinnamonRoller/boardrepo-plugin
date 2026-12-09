# boardsim

Verified multi-physics simulation for PCBs. Give it a KiCad board (or boardsim JSON) and a load
case ("12 V in, 2 A through the motor, 25 C still air, inside this box") and it estimates power,
circuit voltages, copper current and IR drop, board temperatures, firmware behaviour and
enclosure air temperature, coupled together. Every engine is checked against something with a
known answer (hand calculations, reference simulators, datasheets); the numbers are screening
estimates with stated uncertainty, not certification.

Read [VISION.md](VISION.md) (why), [docs/DESIGN.md](docs/DESIGN.md) (module contract and
coupling order) and [JOURNAL.md](JOURNAL.md) (decisions, limits, open issues).

## Install

```bash
pip install -e ".[mcp]"          # add ",dev" for pytest; ",cad" for optional enclosure CAD
```

External tools (the simulations that need them skip with a clear message when absent):
`ngspice` (Circuit), `arm-none-eabi-gcc` + newlib and Renode (Firmware, `scripts/install_renode.sh`).
Or use the [Docker image](#docker), which has all of them.

## Quickstart: command line

```bash
boardsim import board.kicad_pcb --out board.json       # KiCad -> boardsim JSON (optional)
boardsim example-load board.kicad_pcb > load.json      # template load case; edit supplies/loads
boardsim run board.kicad_pcb load.json --out results.json
boardsim run board.json load.json --sims power,heat -o max_iter=5 -o heat.cell_mm=1.0
```

`run` prints a table (status and time per simulation, hottest parts, largest losses, findings
worst first, uncertainty) and writes everything to `--out`. Exit code 0 = no errors, 1 = an error
finding or a failed simulation, 2 = bad usage. A simulation that fails or cannot run (no ngspice,
no supplies, no enclosure) is recorded and the rest continue.

A load case is JSON (`boardsim.model.LoadCase`): `ambient_c`, `airflow_m_s`, `supplies`
(`net`, `voltage_v`, `at: "J1.1"`), `loads` (`source`, `sink`, one of `current_a` /
`resistance_ohm` / `power_w`), `overrides` per part, and optionally `enclosure` and `firmware`.
See `benchmarks/power/example_load.json`.

Python: `from boardsim.coupled import run_all; results = run_all(board, load)` returns
`{"power": SimResult, ..., "overall": SimResult}`.

## Quickstart: MCP server (Claude Code and other MCP clients)

```bash
pip install -e ".[mcp]"
claude mcp add boardsim -- python -m boardsim.mcp_server
```

Then ask Claude things like "import ~/boards/motor.kicad_pcb, run it at 24 V and 20 A, and tell me
which parts are too hot". Tools: `import_board`, `simulate`, `simulate_one`, `list_simulations`,
`explain_result`. Results are compact (summaries, findings, key numbers, assumptions and
uncertainty), not full maps; use the CLI `--out` for those. With Docker:
`claude mcp add boardsim -- docker run -i --rm -v "$PWD":/work boardsim`.

## The six simulations

| Sim | Method | Verified accuracy (details in `benchmarks/` and JOURNAL.md) |
|---|---|---|
| **Power** | Analytic per-part loss models (I^2R, Rds(on)(T), regulator efficiency, Vf*I) | Equals a hand calculation within 0.5 % and Circuit within 0.2 % per part; real boards +/-10-20 % per part |
| **Circuit** | Netlist built from the board, solved by ngspice (behavioural regulators, Rds(on)(T) switches) | Analytic circuits within 0.5 %; ngspice-42 reference suite 42/49, Xyce curated subset 51/73 (70 %, full runnable pool 83 %) |
| **Heat** | Own layered finite-volume board model (copper, vias, convection, radiation, package theta) | Analytic cases 1e-9 to 3 %, energy balance 1e-12; **reads 10-18 % low (mean -15 %) on nine JEDEC datasheet theta_JA rows**, not yet corrected |
| **Copper** | Own 2D resistive-mesh DC solver over the real copper; IPC-2152/2221 limits | Traces, via barrels and arrays within 1 % of hand calculation; tilted traces up to +2.4 % (grid staircasing) |
| **Firmware** | Renode MCU emulation with ADC inputs from circuit voltages; arm-none-eabi-gcc build | ADC codes exact within 1 LSB; reproduces Renode's published F072 ADC values; a wrong divider is caught. STM32G0/F0 ADCs only (F4, nRF52840 have no Renode ADC model) |
| **Case** | Lumped network board -> internal air -> walls -> outside, vents, material database | Textbook examples within 1 %; sealed-cabinet curves -10 % to +5 %; wall heat flux -8 % to +19 %; material limits are typical values |

### How they are coupled

Power -> Circuit (refines losses and net voltages) -> Heat; temperatures feed back into
Circuit/Power (Rds(on) rises with temperature) until the largest part temperature change is
< 1 C or 10 iterations. Copper then runs with Heat's temperature map and its I^2R loss map goes
into a final Heat pass. Firmware gets the circuit's net voltages. Case computes the enclosure's
internal air temperature (total losses = parts + copper) and Heat is re-run with that as
ambient (still air inside the box). Options: `{"sims": [...], "max_iter": 10, "tol_c": 1.0,
"heat": {...}, "copper": {...}}`.

## Docker

```bash
docker build -t boardsim .                                   # full: ngspice, ARM GCC, Renode
docker build -t boardsim:slim --build-arg WITH_RENODE=0 .    # without Renode
docker run -i --rm -v "$PWD":/work boardsim                  # MCP server on stdio
docker run --rm -v "$PWD":/work boardsim boardsim run /work/board.kicad_pcb /work/load.json
```

## Tests

```bash
pytest -m "not slow"     # fast suite
pytest                   # everything, including benchmarks that run Renode/ngspice suites
```
