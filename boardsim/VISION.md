# boardsim — vision

**One sentence:** take a real PCB design (KiCad, or BoardRepo's data later) plus a load case
("24 V in, 20 A through the motor, 25 °C still air, inside this box") and tell the designer,
with numbers they can trust, whether the board survives: how hot each part gets, how much power
it draws, which copper is overloaded, what the circuit's voltages are, whether the firmware
reads sane values, and whether the case melts.

## The six simulations

| # | Simulation | Question it answers | Engine |
|---|---|---|---|
| 1 | **Power** | How much power does the board draw and lose, at idle and full load? | Per-part loss models from datasheet values; later fed by Circuit |
| 2 | **Copper** | Is any trace, pour or via carrying more current than it should? What is the voltage drop? | Own 2D resistive-mesh DC solver over the real copper; IPC-2152 limits |
| 3 | **Circuit** | What are the voltages and currents in the circuit? | ngspice |
| 4 | **Heat** | How hot is every part and every region of the board? | Own layered finite-volume board thermal solver |
| 5 | **Firmware** | Does the board's own firmware run, and read the voltages the circuit sim predicts? | Renode (MCU emulator) |
| 6 | **Case** | How hot is the air inside the enclosure, and are the materials within their limits? | Lumped enclosure heat model + material database |

They are **coupled**: circuit → part losses → heat → (hotter MOSFETs have higher resistance)
→ circuit again, until temperatures settle; circuit voltages feed the firmware's ADC inputs;
total loss feeds the case.

## Principles

1. **Verified, not plausible.** Every engine is tested against something with a known answer:
   exact hand calculations, other simulators' published reference outputs, or real lab
   measurements. A benchmark table in the repo says how close we get, and where we don't.
2. **Honest output.** Results carry their assumptions and uncertainty. "MOSFET Q3: 118 °C
   (±15 °C; assumes still air, no heat sink)" beats a single confident number.
3. **Plain functions, JSON in and out.** Each simulation is a pure Python function
   `run(board, load_case, options) -> result dict`. No hidden state, no location assumptions —
   so the same code runs on a laptop today, in Docker, and on Modal later.
4. **One container image** holds every external tool (ngspice, Renode, compilers), so results
   are reproducible anywhere.
5. **MCP front door.** A small MCP server exposes the simulations so Claude (and any MCP client)
   can drive them; this is what eventually plugs into BoardRepo.

## Roadmap

1. **Now (personal use):** the library, the six simulations, the benchmark suite, a local MCP
   server, a Dockerfile. Lives on branch `board-sim` of the boardrepo-plugin fork, in `boardsim/`.
2. **Next:** run it on Modal as per-job functions, scale to zero, so others can use it.
3. **Later:** read boards straight from BoardRepo's hosted data; propose the tools to the
   BoardRepo team.

## Not goals (for now)

- Full 3D airflow (CFD) — 100× the compute for modest gain over good lumped models.
- Electromagnetic / signal-integrity / RF simulation.
- Replacing a lab: results are for catching problems early, not for certifying a product.
