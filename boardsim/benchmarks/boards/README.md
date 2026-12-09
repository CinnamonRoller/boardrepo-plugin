# Real KiCad example boards

Used by `tests/test_kicad.py` (and available to every other module as realistic inputs).
All come from the KiCad project's own `demos/` directory
(<https://gitlab.com/kicad/code/kicad>). Large files are stored gzip-compressed
(`*.kicad_pcb.gz`, `*.kicad_sch.gz`) to keep the repo small; `boardsim.io.kicad` reads
them directly. `gunzip -k` them to open in KiCad. 3D models, libraries and docs were not copied.

| dir | KiCad file format | source (git ref) | layers | what it is | license |
|---|---|---|---|---|---|
| `ecc83_kicad7/` | KiCad 7 (pcb 20221018) | `demos/ecc83/ecc83-pp.*` @ tag `7.0.11` (8b7c6b9d) | 2 | ECC83 valve push-pull preamp, one GND pour | CC BY-SA 4.0 (KiCad demos, see `LICENSE.README` in the KiCad repo) |
| `pic_programmer_kicad6/` | KiCad 6 (pcb 20211014) | `demos/pic_programmer/*` @ tag `6.0.11` (2627ca5d) | 2 | Serial PIC programmer: 7805 linear regulator + LT1373 boost converter (power stage), GND pour, hierarchical schematic (2 sheets) | CC BY-SA 4.0 (KiCad demos) |
| `tinytapeout_demo/` | KiCad 9 (pcb 20241229) | `demos/tiny_tapeout/*` @ master 8ccc6298 (2026-12-08) | 4 | Tiny Tapeout demo board: RP2040, LDOs, 104 filled zone polygons, 405 vias, defined stackup with prepreg sub-layers | Apache-2.0 (`LICENSE.txt`, shipped with the demo) |
| `royalblue54l_feather/` | KiCad 9 (pcb 20241229) | `demos/royalblue54L_feather/*` @ master 8ccc6298 | 8 | RoyalBlue54L Feather (nRF54L15 + nPM1300 PMIC with buck regulators), 298 filled zone polygons, castellated edge pads | CERN-OHL-P v2 (`LICENSE`, shipped with the demo) |

Notes
- The KiCad 6/7 versions were taken from release tags on purpose, to exercise the older
  file syntaxes (`fp_text reference`, `(net N)` numbers, `(width ...)` instead of stroke).
- Share-alike (CC BY-SA 4.0) applies to the two KiCad-demo boards: modified copies must keep
  that license and credit "KiCad project demos".
