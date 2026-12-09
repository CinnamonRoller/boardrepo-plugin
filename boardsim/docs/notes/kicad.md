# KiCad import (`boardsim.io.kicad`, `boardsim.io.sexpr`)

## API
- `load_pcb(path) -> Board`: reads a `.kicad_pcb` (or `.kicad_pcb.gz`).
- `load_project(pcb_path) -> Board`: runs `load_pcb`, then merges the fields from the sibling
  `<stem>.kicad_sch` hierarchy into `Component.params`.
- `load_schematic(path) -> {ref: {value, footprint, lib_id, fields}}`.
- Helpers: `parse_value`, `infer_kind`, `map_field`, `arc_points_3`, `point_in_polygon`,
  `polygon_area`, `load_pcb_outline_holes`.
- `sexpr.parse/parse_file`: a regex-tokenised S-expression parser. A 3.4 MB board parses in
  about 0.2 s. Quoted atoms come back as `QStr` (a `str` subclass).

## Supported
- File formats: KiCad 6 (20211014), 7 (20221018), 8, 9 (20241229) and the KiCad 10 syntax
  `(net "name")`. All of these are tested on real boards except KiCad 8 and 10, which are
  covered only by synthetic tests. KiCad 5 `module` is accepted as an alias but has not been tested.
- **Outline**: built from Edge.Cuts `gr_line/arc/rect/circle/poly/curve`, plus Edge.Cuts
  graphics inside footprints. Open pieces are chained end to end within a 0.01 mm tolerance,
  and the largest closed loop is the outline. It is normalised to positive shoelace area on
  the raw (+y down) coordinates. Arcs are cut into chords with at most 0.01 mm deviation and
  at most 10° per chord. Legacy centre+angle arcs are also handled. If there is no closed
  loop, the outline falls back to the bounding box of all copper plus 1 mm.
- **Stackup**: copper and core/prepreg layers come from `(setup (stackup))`. Mask, silk and
  paste layers are skipped. A dielectric declared with `addsublayer` (several plies inline)
  becomes one layer whose thickness is the sum of the plies. A zero or missing dielectric
  thickness gets the remaining board thickness spread across it. When there is no stackup
  section, the importer uses N copper layers from the layer table, each 35 µm, with the
  rest of `(general (thickness))` (default 1.6) split evenly among the dielectrics. `k`
  is left at None so the Heat module applies its FR4 defaults.
- **Copper layer order** is by name (F.Cu, In1..InN, B.Cu), not by layer id, because KiCad 10
  renumbered the ids.
- **Footprints → Component**: `ref`, `value`, `footprint`, `at`, `rotation_deg`, and
  `side` (bottom when the footprint layer is B.Cu). `pins` comes from the pads, as
  pad number → net. Pads with an empty number (mechanical) are left out of `pins`. Other
  footprint properties go into params through the same field mapping as the schematic,
  because KiCad 8+ copies the symbol fields onto footprints.
- **Pads**: absolute position = footprint position + local position rotated by the
  footprint angle. KiCad's positive angle is CCW on screen with +y down, so local `(x, y)`
  maps to `(x·cos + y·sin, −x·sin + y·cos)`. The pad's own angle in the file is already
  absolute. Size is the axis-aligned bounding box of the rotated pad. For custom pads it is
  the bounding box of the anchor plus the primitives. Layers expand `*.Cu` and `F&B.Cu` to
  real copper layers and drop mask and paste layers. `drill_mm` is set for thru_hole pads
  only; for oval drills the smaller dimension is used.
  NPTH pads (`np_thru_hole`) are **skipped**, since they are bare holes with no copper.
  Bottom-side footprints need no extra mirroring, because KiCad stores flipped footprint
  children already mirrored. This is checked by the test that track endpoints carry the net
  of the pad they land on: more than 99% match on all 4 boards, including rotated and
  bottom-side parts.
- **Tracks**: `segment` entries, plus `arc` entries cut into chords (every chord is a
  `Track` with the same width and net).
- **Vias**: through, blind and micro vias. The span is the sorted pair from `(layers a b)`.
- **Zones**: only the filled polygons (`filled_polygon`) are used, one `Zone` per filled
  polygon and per layer. The zone outline (`polygon`) is ignored. A keep-out or rule area
  has no fill, so it produces nothing. Arcs inside `pts` are cut into chords.
- **Nets**: the board's net table, plus any name seen in a `(net "name")`. The empty net 0
  is dropped. Unconnected pads have `net == ""`.
- **Schematic merge** (`load_project`): follows the sheet hierarchy recursively
  (`Sheetfile` in KiCad 7+, `Sheet file` in KiCad 6), also accepting `.gz` files. A
  symbol is matched to its footprint by reference. References are collected from the
  `Reference` property, from every `(instances … (reference))` entry, and, for KiCad 6,
  from the root `(symbol_instances)` table. Power symbols (`#…`) and unannotated symbols
  (`R?`) are skipped. On a clash, schematic fields win over footprint properties. The PCB
  value and footprint stay authoritative and are filled from the schematic only when empty.
- **Field → param mapping** (case, `_`, `.`, `-` and spaces are ignored):
  - `Rds_on`/`RDS(on)` → `rds_on_ohm`; `ThetaJA`/`RthJA` → `theta_ja_c_w` (likewise JC and JB)
  - `Tj_max` → `tj_max_c`; `Vf` → `vf_v`; `Iq` → `quiescent_a`; `Efficiency` → `efficiency` (a `%` value becomes a fraction)
  - `Power`/`Pd` → `power_w`; `Current`/`Imax` → `current_rating_a`
  - `Package` → `package`; `MCU` → `mcu_part`; `Kind` → `kind`
  - `Sim.Library`/`Spice_Lib_File` → `spice_model`; `Sim.Name`/`Spice_Model` → `spice_subckt`
  - Numbers are parsed with units, so `"29 mΩ"` gives 0.029. A field that does not parse is
    kept under its original name as a string, and so is every other unknown field (`MPN`,
    `LCSC`, `Sim.Device`, `Sim.Pins`, …). `Datasheet`, `Description`, `ki_*`, `Sheetfile`
    and similar fields are dropped.
- **Derived params**:
  - `kind`, in this order: mechanical footprints (MountingHole, Fiducial, TestPoint and
    similar) → `other`; then schematic `lib_id` hints (`Regulator_Linear:`,
    `Transistor_FET:`, `MCU_`, `Device:R/C/L/D/LED`…); then the reference prefix, refined
    by regexes on the value (MCU families, LDO and buck part numbers, FET and BJT part
    numbers). A transistor of unknown type gets `other`, not a guess.
  - `package` is the footprint name without the library.
  - `body_size_mm` is the courtyard bounding box (else the fab layer, else the pads),
    axis-aligned after rotation.
  - `resistance_ohm`, `capacitance_f` and `inductance_h` are parsed from the value.
  - `mcu_part` is the value when the kind is `mcu`.
  - `lib_id` is set when a schematic is present.
- **`parse_value`**: handles SI prefixes (`m` is milli, `M` is mega, `meg` is also
  accepted), RKM notation (`4k7`, `2R2`, `R010`, `4n7`), units, and trailing text
  (`100nF/50V`, `10k 1%`). A bare number for a capacitor or inductor is ambiguous and gives
  None.

## Not supported / limitations
- **Board cut-outs**: interior Edge.Cuts loops are detected (`load_pcb_outline_holes`), but
  `Board` has no field for them. See the model change request below.
- **Zone holes**: `Zone.holes` is always empty. KiCad stores fills *fractured*: holes are
  joined to the outer edge by zero-width slits, so each `filled_polygon` is one simple ring
  with the holes already cut out. Consumers that rasterise with even-odd or nonzero filling
  get the right copper. Consumers that need explicit holes would have to un-fracture.
- Pad shape detail: the pad size is only its axis-aligned bounding box. Rounded corners,
  chamfers and the real shape of rotated or custom pads are lost, so copper area is
  overestimated for pads at 45° and for custom pads.
- Padstacks with a different size per layer (KiCad 9) use only the first `size`.
- Thermal relief spokes exist only implicitly, as gaps in the filled polygons.
- No netlist import and no schematic connectivity. Nets come from the PCB only.
- Not imported: text, silk, graphics, net classes and design rules, teardrops (they live in
  the zone fills as generated zones), groups, dimensions, embedded 3D models.
- When a schematic has several projects' `instances`, references from every project are
  merged.
- `kind` is a heuristic. Boost converters, crystals and switches become `ic` or `other`.
  `regulator_buck` is matched from known buck part numbers or `Regulator_Switching:`, which
  can be wrong for boost or inverting parts in that library (boost names are excluded).

## Surprises
- **RoyalBlue54L**: every one of its 183 vias is written as `via blind` with layers
  F.Cu–B.Cu and `(drill 0.00001)`, which is probably a design trick. They are imported
  as-is, so `drill_mm` is 1e-5. The Copper and Heat modules should treat a drill below
  about 0.05 mm as "no barrel data" rather than as a real barrel.
- **RoyalBlue54L**: the castellated J1 pads sit exactly on the board edge. The test allows
  pads within their own size of the outline.
- **Tiny Tapeout demo**: has about 150 footprints with no schematic symbol (stitching-via
  footprints `STITCH1` with duplicate references, logos, `REF**`). These are kept as
  components of kind `other`. Duplicate references are possible, and `Board.component(ref)`
  returns the first match.
- **KiCad stackup**: prepreg declared with `addsublayer` packs several plies into one
  `(layer …)` node.
- **KiCad 10**: writes `(net "GND")` with no net numbers. Both forms are handled, using
  `QStr` to tell `(net 1)` from `(net "1")`.
- **`Device:C` vs `Device:Crystal_Small`**: a plain prefix match on the library id called a
  32.768 kHz crystal a capacitor (C = 32768 F). Library ids are now matched as
  `Device:C(_|$)`.

## Model change requested (not made)
- `Board.outline_holes: list[list[Point]] = []` for interior board cut-outs. The importer
  already computes them (`load_pcb_outline_holes`). This is an additive change.
