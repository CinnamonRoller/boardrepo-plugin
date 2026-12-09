# System benchmarks: real boards measured in a lab

These benchmarks run the whole suite (Power → Circuit → Heat → Copper) on a real board
and compare the result with lab measurements: temperatures under a stated load,
efficiency or power loss, and voltages. All six come from TI motor-drive reference
designs. For each one, the design guide (the test report) and the Altium layout are public.
The layouts are converted to KiCad here, so `boardsim.io.kicad.load_pcb` can read them.

| Rank | id | Board | Layout | Measured data | Verdict |
|---|---|---|---|---|---|
| 1 | `tida-010056` | 54 V 1.5 kW, 6× CSD19536KTT D2PAK, 70×69 mm, 4L 2 oz | ✔ (fab stack-up) | Max FET temp at 26.6/22.9 A RMS (no heat sink, still air); temp-vs-current curve; **inverter loss tables** (2.6–16.7 W) at 100/95 % duty | **Best**: no heat-sink unknowns; loss and temperature measured at the same points |
| 2 | `tida-01485` | 36 V 1 kW, 3× CSD88599Q5DC, 50×36 mm, 4L 2 oz | ✔ (fab stack-up) | 11-point table: FET temp vs current × airflow (0–500 LFM) × heat sink; loss tables at 0 and 300 LFM | Very good; the airflow sweep tests the convection model |
| 3 | `tida-010956` | 48 V 85 A, 12× onsemi NTMTSC1D6N10MC, 98×80 mm, **8 layers** | ✔ (+ Gerbers) | One point: 26.2 A RMS, 16 kHz, **28 °C ambient**, no heat sink → MOSFET 73.5 °C (rise 45.5 °C) | Good full-chain test (losses must be predicted); onsemi thermal data still needed |
| 4 | `tida-00774` | 18 V 1 kW, 6× CSD88584Q5DC (2 in parallel), 65×60 mm, 4L 2 oz | ✔ (fab stack-up) | No heat sink: 33 A → 87.9 °C, 31.8 A → 88.9 °C. With heat sink: 42 A → 85.3 °C, 48.2 A + 200 LFM → 86.2 °C. Four efficiency tables | Use the no-heat-sink points; the heat sink is not specified |
| 5 | `tida-010276` | 36 V 50 A GaN, 6× LMG3100R017, 4L 2 oz | ✔ (+ Gerbers) | Board loss vs current at 20/40/80 kHz (plot, digitized), 27 °C still air; thermal images with an undefined fan | Benchmark for the Power sim; the thermal points are only qualitative |
| 6 | `tida-010250` | 230 VAC 1 kW IGBT inverter, 2L, 140×140 mm | ✔ | Only "heat sink 32 °C at 460 W" | Not recommended |

## Contents of each directory

- `benchmark.json` holds:
  - the source URLs, document IDs and SHA-256 hashes;
  - board facts: size, layers, stack-up with its source, and key parts with positions;
  - datasheet numbers (RθJA/RθJC/RθJB, Rds(on) at 25 °C and hot, Qg, Qrr);
  - the exact test conditions;
  - every measured number, with the table or figure and page it comes from;
  - the simplifying assumptions a simulation needs;
  - data-quality problems found in the source.
- `design/TIDA-<id>.kicad_pcb.gz` is KiCad 7's conversion of TI's Altium `.PcbDoc`. It has no 3D models.

Page numbers are printed page numbers, which equal the PDF page index for these documents.
Part positions are in mm from the top-left corner of the board-edge bounding box, with +y pointing down.

## Tools

- `tools/fetch_and_convert.sh [workdir]` downloads the TI zips, which need no login, checks
  their hashes, and runs `tools/convert_altium.py`. It needs KiCad 7's `pcbnew`
  (`apt-get install --no-install-recommends kicad`). The output is not byte-identical
  between runs because KiCad assigns new UUIDs.
- `PYTHONPATH=src python3 benchmarks/system/tools/check_benchmarks.py` checks that every
  JSON file parses, that every measurement cites a page, and that every board loads with
  `load_pcb`. It passes on all six.

## Before simulating, note

1. **Stack-up is not in the converted `.kicad_pcb`.** KiCad 7's Altium importer drops it,
   so the importer falls back to its default. Pass the stack-up from `benchmark.json`
   `board.stackup` instead. For 00774 and 01485, the stack-up stored inside the `.PcbDoc`
   is a stale template (1 oz, 59 mil dielectric). The fab drawings say 2 oz on all four
   layers and 1.6 mm total.
2. **Measured "loss" covers the whole board**: DC input power minus inverter output power
   from a power analyzer. It includes the FETs, shunts, copper, gate driver and bias supplies.
   Compare the simulated total, not individual parts.
3. **Thermal-camera "max FET temperature" is a surface temperature** of the package top
   (or the hottest pixel), not Tj.
4. **Ambient is stated only for 010956 (28 °C) and 010276 (27 °C).** For the others, use
   the off-board spot in the thermal image (24.6–30.2 °C) and report the sensitivity.
5. **Switching loss is never measured separately.** At 100 % trapezoidal duty it is nearly
   zero (only commutation edges switch). This makes the 100 %-duty rows of 010056, 01485
   and 00774 the cleanest tests of conduction loss plus heat.
6. Thick motor and supply cables on the power pads carry heat away. They are not in the
   layout, so expect a few °C of error.

## Licence

Every TI zip contains TI's *Important Notice for TI Design Information and Resources*.
It allows use, copying and modifying only "in connection with the development of
applications that include the TI product(s) identified", and grants no other licence.
Putting the converted boards in a **public** repository is therefore not clearly allowed.
`fetch_and_convert.sh` can rebuild them, so you could keep `design/*.gz` out of git
(for example with a `.gitignore` here) if that is a concern. See `docs/notes/system-benchmarks.md`.
