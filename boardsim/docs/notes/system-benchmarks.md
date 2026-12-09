# System benchmarks (measured hardware): research notes

Status 2026-12-09. Data lives in `benchmarks/system/` (one `benchmark.json` per board,
plus the converted KiCad layout and the tools). This file records what was found, what
blocked us, and what to do next.

## Goal

Find real boards whose design files and lab measurements are both public, so that the
coupled Power → Circuit → Heat → Copper chain can be scored against reality (tier 3,
"Measured", in DESIGN.md).

## Findings

### Design files are obtainable without a TI login (the key result)

On each TI tool page, the **"CAD/CAE symbol"** zip is the complete Altium project,
`.PcbDoc` included. All six designs serve this zip from `https://www.ti.com/lit/zip/<docid>`
with no login:

| Design | Altium zip | Gerber zip |
|---|---|---|
| TIDA-00774 | TIDRQU2 ✔ | TIDCDE6: login |
| TIDA-01485 | TIDRSH7 ✔ | TIDCDS4: login |
| TIDA-010056 | TIDRZV4 ✔ | TIDCFI2: login |
| TIDA-010956 | TIDMD40A ✔ | TIDCGQ2A ✔ |
| TIDA-010276 | TIDMDT1B ✔ | TIDCGV2 ✔ |
| TIDA-010250 | TIDMBI9 ✔ | TIDCGE6: login |

The Gerber zips of the older designs redirect to `login.ti.com`. The proxy here refused
that redirect, so they are treated as needing an account. The layer-plot PDFs (TIDRQU1,
TIDRSH6, TIDRZV3, …) are public and contain the **fab drawing with the stack-up** on page 11.

### The Altium → KiCad conversion works

- KiCad 7.0.11 (Ubuntu apt) converts all six boards through the `pcbnew` Python API:
  `LoadBoard(path, IO_MGR.ALTIUM_DESIGNER)`. KiCad 7 does not auto-detect `.PcbDoc`.
- Footprints, tracks, vias and **filled** copper pours come across. Board sizes match the
  guides. The one exception is 010276: its CAD outline is 146.5×90.3 mm, but the guide
  says 90×112 mm.
- Our `boardsim.io.kicad.load_pcb` reads all six in 0.1–0.6 s (checked by
  `benchmarks/system/tools/check_benchmarks.py`).

The conversion has these losses:

- **The stack-up is dropped.** The output has no `(stackup)` block and a default 1.6 mm
  thickness, so the stack-up is recorded in `benchmark.json` instead.
- The stack-up stored inside the `.PcbDoc` is a **stale template for 00774 and 01485**:
  1.4 mil Cu and 59.2 mil dielectric. It contradicts their fab drawings, which say 2 oz on
  all layers and 1.6 mm, so never trust the Altium stack without checking the fab drawing.
  For 010956 (8 layers) and 010276 no fab drawing with a stack-up was found, so the Altium
  values are used. For 010956 the total comes to only ~1.23 mm, which is unconfirmed.
- Some Altium dimension objects are dropped, and mechanical layers move to Eco/User layers.
- 010276 gave integer-overflow warnings during import.
- 010250 has 6 unfilled copper zones that need a refill before use.

### The measurements, ranked by how well we can simulate them

1. **TIDA-010056** (TIDUEQ9A). Natural convection with no heat sink. Six-point loss tables
   (2.6–16.7 W) and maximum FET temperature at the same operating points, plus a digitized
   temperature-vs-current curve. Ambient is not stated.
2. **TIDA-01485** (TIDUDE5). FET temperature against current × airflow (0/300/400/500 LFM),
   with and without a heat sink. Loss tables at 0 and 300 LFM. At the same current the loss
   differs by about 20 % between 0 and 300 LFM. That is the Rds(on)(T) feedback, which makes
   it a ready-made benchmark for the coupled iteration.
3. **TIDA-010956** (TIDUF82B). The only TI board here with an **explicit ambient (28 °C)**,
   and it has 8 layers. There is just one point (26.2 A RMS → 73.5 °C, rise 45.5 °C) and no
   loss data, so Power has to predict the loss. This is the truest end-to-end test.
4. **TIDA-00774** (TIDUCL0). The headline 42 A / 85.3 °C case uses a heat sink that is not
   specified, so it is weak. The no-heat-sink 33 A / 87.9 °C point is usable. Four
   efficiency tables; two rows of Table 10 are impossible (output > input power).
5. **TIDA-010276** (TIDUF86A, GaN). Board loss vs current at 20/40/80 kHz, digitized from
   the plot. This separates switching loss from conduction loss, which is good for Power.
   The thermal images used "a fan at a distance", so they are only qualitative.
6. **TIDA-010250** (TIDUF31B). Almost no numbers. Not recommended.

### Open-source KiCad alternatives

A quick search found KiCad motor controllers: VESC `vedderb/bldc-hardware`, the OSHW
150 kW VESC fork, incutec OpenESC, and the robotont driver board. None of them publish a
thermal measurement with defined conditions (current, ambient, airflow, duration). Now that
the TI layouts import into KiCad, the main reason to prefer native KiCad projects is gone.
They remain an option if someone publishes a FLIR test with stated conditions.

## Access problems

- `onsemi.com` was blocked by this environment's proxy (403). The NTMTSC1D6N10MC
  datasheet (MOSFET for 010956) was not fetched. Its Rds(on) at 25/125 °C comes from
  TIDUF82B Table 2-1, but **RθJC is missing**. Fetch it before simulating 010956.
- The Gerbers of the older TI designs need a TI account (not needed, since the `.PcbDoc` has everything).
- All other TI documents (design guides, datasheets, layer plots, Altium zips) downloaded
  freely with `curl -L` and a browser User-Agent.

## Licence

TI's notice in each zip allows use, copying and modifying only for developing applications
that use the TI parts, and grants no other licence. The converted `design/*.kicad_pcb.gz`
files (280–910 KB each, about 2.9 MB in total) are on disk but **not committed**. Decide before
committing them to a public branch. `benchmarks/system/tools/fetch_and_convert.sh`
regenerates them from TI's URLs.

## Modelling assumptions every system benchmark needs

These are listed in detail in each `benchmark.json`.

- **Trapezoidal 120° commutation (010056, 01485, 00774).** Two FET positions conduct the DC
  link current; I_flat ≈ I_winding_rms·√(3/2).
- **100 % duty vs 95/90/85 % duty.** At 100 % there is essentially no PWM switching. At
  lower duty, add switching loss plus freewheeling or dead-time loss.
- **Sinusoidal FOC (010956, 010276).** Each switch carries I_rms/√2. Switching loss depends
  on the driver's slew settings, which are not stated for 010956.
- **Rds(on)(T)** comes from the datasheet's normalized curve, about 1.5–1.6× at 120–125 °C.
- **Measured loss covers the whole board**, and **measured temperature is a surface value**
  (the hottest pixel in the IR image, emissivity 0.95 where shown).
- **Unknowns to treat as inputs with uncertainty:** ambient (where not stated), board
  orientation (assume horizontal), cable heat sinking, and heat sink + TIM (00774, 01485,
  010276 heat-sink cases).

A rough check on 010056 at 100 % duty and 25.5 A RMS: FET conduction ~5.9 W + shunt
~0.5 W + driver ~0.55 W ≈ 7 W, against 9.4 W measured. The gap of about 2–3 W is copper,
commutation and capacitor loss, which is exactly what the coupled Copper + Power sims
should explain.

## Recommendations

1. Start with **010056 at 100 % duty**. Feed in the measured loss and check Heat alone
   (target hotspot 89.7 °C ±5 °C at ~29 °C ambient). Then let Power predict the loss and
   check it against Table 6.
2. Next, the **01485 airflow sweep**, to validate the forced-convection h(LFM) model.
3. Then **010956** as the blind end-to-end test, after fetching the onsemi datasheet.
4. Use **010276 Fig. 4-25** for the GaN switching-loss model in Power.
5. Write `tests/test_system_benchmarks.py`, which nobody has written yet. It should mark
   these benchmarks as tier 3 with loose tolerances (±10 °C on temperature, ±25 % on loss)
   until we know how well we do.
6. Optional: a later KiCad (8/9) may import the Altium stack-up. Re-check, or write a small
   `.PcbDoc` stack reader. The `V9_STACK_LAYER*` keys in the Board6 record are easy to
   parse, but are stale for some designs.

Sources (search): [vedderb/bldc-hardware](https://github.com/vedderb/bldc-hardware),
[OSHW 150KW VESC](https://pcbway.com/project/shareproject/OSHW_150KW_VESC_motor_controller.html),
[incutec OpenESC](https://hub.allspice.io/AllSpiceMirrors/incutec-OpenESC-30x30),
[robotont driver board](https://github.com/robotont/robotont-electronics-driver-board),
[KiCad made-with: motor controllers](https://kicad.org/made-with-kicad/categories/Motor-Controller).
