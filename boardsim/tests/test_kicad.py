"""Tests for boardsim.io.kicad (KiCad import) and boardsim.io.sexpr.

Two kinds of test:
  * synthetic: tiny hand-written files whose every expected number is worked out by hand
    (rotation conventions, arcs, blind vias, field mapping, KiCad 10 net names...);
  * real boards in benchmarks/boards/ (KiCad 6, 7 and 9 files): counts, geometry sanity,
    pad<->track net consistency, JSON round-trip.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from boardsim.io import kicad
from boardsim.io.kicad import (arc_points_3, infer_kind, load_pcb, load_project,
                               load_schematic, map_field, parse_value, point_in_polygon,
                               polygon_area)
from boardsim.io.sexpr import QStr, SExprError, parse
from boardsim.model import board_from_json, to_dict

BOARDS = Path(__file__).resolve().parents[1] / "benchmarks" / "boards"

# ---------------------------------------------------------------- s-expressions


def test_sexpr_basic_and_quotes():
    (n,) = parse('(a 1 "two words" (b "x\\"y") (c) "")')
    assert n[0] == "a" and n[1] == "1" and not isinstance(n[1], QStr)
    assert n[2] == "two words" and isinstance(n[2], QStr)
    assert n[3] == ["b", 'x"y']
    assert n[4] == ["c"]
    assert n[5] == "" and isinstance(n[5], QStr)


def test_sexpr_unbalanced():
    with pytest.raises(SExprError):
        parse("(a (b)")
    with pytest.raises(SExprError):
        parse("(a))")


# ---------------------------------------------------------------- values / kinds

@pytest.mark.parametrize("text,kind,expected", [
    ("10k", None, 10e3), ("4.7uF", None, 4.7e-6), ("2R2", None, 2.2), ("4k7", None, 4700),
    ("R010", None, 0.01), ("1M5", None, 1.5e6), ("100nF/50V", None, 100e-9),
    ("10 kΩ", None, 10e3), ("10kR", None, 10e3), ("12 mΩ", None, 0.012),
    ("1meg", None, 1e6), ("100µF", None, 100e-6), ("2,2u", None, 2.2e-6),
    ("0.1uF 50V", None, 0.1e-6), ("4n7", None, 4.7e-9), ("92%", None, 0.92),
    ("45 °C/W", None, 45.0), ("100", "resistor", 100.0), ("100", "capacitor", None),
    ("DNP", None, None), ("BC307", None, None), ("", None, None),
])
def test_parse_value(text, kind, expected):
    got = parse_value(text, kind)
    if expected is None:
        assert got is None
    else:
        assert got == pytest.approx(expected, rel=1e-9)


@pytest.mark.parametrize("ref,value,fp,lib,kind", [
    ("R1", "10k", "Resistor_SMD:R_0603_1608Metric", "", "resistor"),
    ("C3", "100n", "", "", "capacitor"),
    ("L1", "10uH", "", "", "inductor"),
    ("D2", "1N4148", "", "", "diode"),
    ("D5", "RED", "LED_SMD:LED_0603_1608Metric", "", "led"),
    ("Q1", "IRLML6344", "", "", "mosfet"),
    ("Q2", "BC847", "", "", "bjt"),
    ("Q9", "XYZ123", "", "", "other"),
    ("U1", "STM32G474RE", "", "", "mcu"),
    ("U2", "AMS1117-3.3", "", "", "regulator_linear"),
    ("U3", "TPS54331", "", "", "regulator_buck"),
    ("U4", "LM358", "", "", "ic"),
    ("J1", "USB_C", "", "", "connector"),
    ("F1", "500mA", "", "", "fuse"),
    ("P5", "MOUNTING_HOLE", "MountingHole:MountingHole_3.2mm_M3", "", "other"),
    ("X1", "anything", "", "Regulator_Linear:LM1117", "regulator_linear"),
    ("Q4", "?", "", "Transistor_FET:AO3400A", "mosfet"),
])
def test_infer_kind(ref, value, fp, lib, kind):
    assert infer_kind(ref, value, fp, lib) == kind


def test_map_field():
    assert map_field("Rds_on", "29 mΩ") == ("rds_on_ohm", pytest.approx(0.029))
    assert map_field("RDS(on)", "0.05") == ("rds_on_ohm", 0.05)
    assert map_field("ThetaJA", "250 °C/W") == ("theta_ja_c_w", 250.0)
    assert map_field("Sim.Library", "m.lib") == ("spice_model", "m.lib")
    assert map_field("Sim.Name", "IRF") == ("spice_subckt", "IRF")
    assert map_field("Spice_Lib_File", "x.lib") == ("spice_model", "x.lib")
    assert map_field("Tj_max", "150°C") == ("tj_max_c", 150.0)
    assert map_field("Vendor", "IR") == ("Vendor", "IR")          # unknown kept as-is
    assert map_field("Datasheet", "~") is None
    assert map_field("Reference", "Q1") is None
    assert map_field("ThetaJA", "n/a") == ("ThetaJA", "n/a")      # unparsable kept raw


# ---------------------------------------------------------------- geometry helpers

def test_arc_points_quarter_circle():
    # quarter circle radius 10 around origin from (10,0) via 45deg to (0,10)
    m = (10 / math.sqrt(2), 10 / math.sqrt(2))
    pts = arc_points_3((10, 0), m, (0, 10))
    assert pts[0] == (10, 0) and pts[-1] == (0, 10)
    assert all(abs(math.hypot(*p) - 10) < 1e-9 for p in pts)
    assert len(pts) >= 10                                # <= 10 deg per chord
    # chord sagitta within tolerance
    for a, b in zip(pts, pts[1:]):
        mid = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
        assert 10 - math.hypot(*mid) <= kicad.ARC_MAX_ERR_MM + 1e-12
    # other direction through the far side: 270 degrees of arc
    far = arc_points_3((10, 0), (-10 / math.sqrt(2), -10 / math.sqrt(2)), (0, 10))
    length = sum(math.dist(a, b) for a, b in zip(far, far[1:]))
    assert length == pytest.approx(10 * 1.5 * math.pi, rel=1e-3)


# ---------------------------------------------------------------- synthetic board

SYN_PCB = r'''(kicad_pcb (version 20241229) (generator "pcbnew")
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" power) (2 "B.Cu" signal)
          (25 "Edge.Cuts" user) (31 "F.CrtYd" user))
  (setup (pad_to_mask_clearance 0))
  (net 0 "") (net 1 "GND") (net 2 "VIN") (net 3 "OUT")
  (footprint "Package_TO_SOT_SMD:SOT-23" (layer "F.Cu") (at 10 10 90)
    (property "Reference" "Q1" (at 0 0 0) (layer "F.SilkS"))
    (property "Value" "IRLML6344" (at 0 0 0) (layer "F.Fab"))
    (property "Rds_on" "50m" (at 0 0 0) (layer "F.Fab"))
    (property "ThetaJA" "250" (at 0 0 0) (layer "F.Fab"))
    (fp_rect (start -2 -1) (end 2 1) (layer "F.CrtYd") (stroke (width 0.05) (type solid)))
    (pad "1" smd rect (at -1 0.95 90) (size 0.6 1.2) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "GND"))
    (pad "2" smd rect (at 1 0.95 90) (size 0.6 1.2) (layers "F.Cu" "F.Paste" "F.Mask") (net 2 "VIN"))
    (pad "3" smd rect (at 0 -0.95 135) (size 1 2) (layers "F.Cu" "F.Paste" "F.Mask") (net 3 "OUT"))
  )
  (footprint "Connector_PinHeader_2.54mm:PinHeader_1x01_P2.54mm_Vertical" (layer "B.Cu") (at 30 5)
    (fp_text reference "J1" (at 0 0) (layer "B.SilkS"))
    (fp_text value "Conn_01x01" (at 0 0) (layer "B.Fab"))
    (pad "1" thru_hole circle (at 0 0) (size 1.7 1.7) (drill 1.0) (layers "*.Cu" "*.Mask") (net "VIN"))
    (pad "" np_thru_hole circle (at 2 0) (size 1 1) (drill 1) (layers "*.Cu"))
  )
  (gr_line (start 0 0) (end 40 0) (layer "Edge.Cuts") (stroke (width 0.1) (type solid)))
  (gr_line (start 0 20) (end 0 0) (layer "Edge.Cuts") (stroke (width 0.1) (type solid)))
  (gr_arc (start 40 15) (mid 38.535534 18.535534) (end 35 20) (layer "Edge.Cuts") (stroke (width 0.1) (type solid)))
  (gr_line (start 40 0) (end 40 15) (layer "Edge.Cuts") (stroke (width 0.1) (type solid)))
  (gr_line (start 0 20) (end 35 20) (layer "Edge.Cuts") (stroke (width 0.1) (type solid)))
  (gr_circle (center 20 10) (end 21 10) (layer "Edge.Cuts") (stroke (width 0.1) (type solid)))
  (segment (start 10.95 11) (end 20 11) (width 0.25) (layer "F.Cu") (net 1))
  (arc (start 20 11) (mid 21 12) (end 20 13) (width 0.25) (layer "F.Cu") (net "GND"))
  (via (at 5 5) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2))
  (via blind (at 6 5) (size 0.45) (drill 0.2) (layers "In1.Cu" "F.Cu") (net 1))
  (zone (net 1) (net_name "GND") (layers "F.Cu" "B.Cu")
    (polygon (pts (xy 0 0) (xy 40 0) (xy 40 20) (xy 0 20)))
    (filled_polygon (layer "F.Cu") (pts (xy 1 1) (xy 39 1) (xy 39 19) (xy 1 19)))
    (filled_polygon (layer "B.Cu") (pts (xy 1 1) (xy 39 1) (xy 39 19)))
  )
  (zone (net 0) (net_name "") (layer "F.Cu") (keepout (tracks not_allowed))
    (polygon (pts (xy 0 0) (xy 1 0) (xy 1 1))))
)
'''

SYN_SCH = r'''(kicad_sch (version 20231120) (generator "eeschema")
  (symbol (lib_id "Transistor_FET:IRLML6344") (at 0 0 0) (unit 1)
    (uuid "11111111-0000-0000-0000-000000000001")
    (property "Reference" "Q1" (at 0 0 0))
    (property "Value" "IRLML6344" (at 0 0 0))
    (property "Footprint" "Package_TO_SOT_SMD:SOT-23" (at 0 0 0))
    (property "Rds_on" "29 mΩ" (at 0 0 0))
    (property "Sim.Library" "models/irlml6344.lib" (at 0 0 0))
    (property "Sim.Name" "IRLML6344" (at 0 0 0))
    (property "Vendor" "Infineon" (at 0 0 0))
    (instances (project "syn" (path "/root" (reference "Q1") (unit 1))))
  )
  (symbol (lib_id "power:GND") (at 0 0 0) (unit 1)
    (property "Reference" "#PWR01" (at 0 0 0)) (property "Value" "GND" (at 0 0 0)))
  (sheet (at 0 0) (size 10 10)
    (property "Sheetname" "sub" (at 0 0 0)) (property "Sheetfile" "sub.kicad_sch" (at 0 0 0)))
)
'''

SYN_SUB = r'''(kicad_sch (version 20231120) (generator "eeschema")
  (symbol (lib_id "Connector:Conn_01x01") (at 0 0 0) (unit 1)
    (property "Reference" "J1" (at 0 0 0)) (property "Value" "Conn_01x01" (at 0 0 0))
    (property "Current" "3A" (at 0 0 0)))
)
'''


@pytest.fixture()
def syn(tmp_path):
    (tmp_path / "syn.kicad_pcb").write_text(SYN_PCB, encoding="utf-8")
    (tmp_path / "syn.kicad_sch").write_text(SYN_SCH, encoding="utf-8")
    (tmp_path / "sub.kicad_sch").write_text(SYN_SUB, encoding="utf-8")
    return tmp_path / "syn.kicad_pcb"


def test_synthetic_stackup_default(syn):
    b = load_pcb(syn)
    assert [l.name for l in b.copper_layers()] == ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
    assert b.thickness_mm() == pytest.approx(1.6)
    assert all(l.thickness_mm == pytest.approx(0.035) for l in b.copper_layers())
    assert [l.kind for l in b.stackup] == ["copper", "dielectric"] * 3 + ["copper"]


def test_synthetic_outline(syn):
    b = load_pcb(syn)
    # 40x20 rectangle with one corner rounded r=5: area = 800 - (25 - pi*25/4)
    assert abs(polygon_area(b.outline)) == pytest.approx(800 - 25 + math.pi * 25 / 4, rel=1e-3)
    assert polygon_area(b.outline) > 0                       # normalised winding
    holes = kicad.load_pcb_outline_holes(syn)                # the r=1 circle cut-out
    assert len(holes) == 1
    assert abs(polygon_area(holes[0])) == pytest.approx(math.pi, rel=1e-2)   # inscribed chords


def test_synthetic_footprint_rotation(syn):
    b = load_pcb(syn)
    q1 = b.component("Q1")
    assert q1.at == (10, 10) and q1.rotation_deg == 90 and q1.side == "top"
    pads = {p.pin: p for p in b.pads if p.ref == "Q1"}
    # KiCad rotates CCW on screen (+y down): local (x, y) -> (x cos + y sin, -x sin + y cos)
    assert pads["1"].at == pytest.approx((10.95, 11.0))
    assert pads["2"].at == pytest.approx((10.95, 9.0))
    assert pads["3"].at == pytest.approx((9.05, 10.0))
    assert pads["1"].size == pytest.approx((1.2, 0.6))       # 0.6x1.2 at 90 deg absolute
    s = 3 / math.sqrt(2)                                     # 1x2 at 135 deg -> bbox
    assert pads["3"].size == pytest.approx((s, s))
    assert pads["1"].layers == ["F.Cu"] and pads["1"].drill_mm is None
    assert q1.pins == {"1": "GND", "2": "VIN", "3": "OUT"}
    # courtyard 4x2 rotated 90 -> 2x4
    assert q1.params["body_size_mm"] == pytest.approx((2.0, 4.0))
    assert q1.params["kind"] == "mosfet"
    assert q1.params["rds_on_ohm"] == pytest.approx(0.05)    # from footprint property
    assert q1.params["theta_ja_c_w"] == 250.0
    assert q1.params["package"] == "SOT-23"


def test_synthetic_bottom_tht_and_netnames(syn):
    b = load_pcb(syn)
    j1 = b.component("J1")
    assert j1.side == "bottom" and j1.value == "Conn_01x01"
    (pad,) = [p for p in b.pads if p.ref == "J1"]            # NPTH hole skipped
    assert pad.layers == ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
    assert pad.drill_mm == 1.0 and pad.net == "VIN"          # KiCad 10 (net "name") form
    assert b.nets == ["GND", "VIN", "OUT"]


def test_synthetic_tracks_vias_zones(syn):
    b = load_pcb(syn)
    assert b.tracks[0].net == "GND" and b.tracks[0].width_mm == 0.25
    arc = b.tracks[1:]
    assert len(arc) >= 18 and all(t.net == "GND" for t in arc)
    assert arc[0].start == (20, 11) and arc[-1].end == (20, 13)
    assert sum(math.dist(t.start, t.end) for t in arc) == pytest.approx(math.pi, rel=1e-2)
    through, blind = b.vias
    assert through.layers == ("F.Cu", "B.Cu") and through.net == "VIN"
    assert through.drill_mm == 0.3 and through.diameter_mm == 0.6
    assert blind.layers == ("F.Cu", "In1.Cu") and blind.net == "GND"
    # zone: the two FILLED polygons (not the outline); keep-out area ignored
    assert [(z.layer, z.net, len(z.outline)) for z in b.zones] == [("F.Cu", "GND", 4), ("B.Cu", "GND", 3)]


def test_synthetic_project_merge(syn):
    b = load_project(syn)
    q1 = b.component("Q1")
    assert q1.params["rds_on_ohm"] == pytest.approx(0.029)   # schematic wins over footprint
    assert q1.params["theta_ja_c_w"] == 250.0                # footprint-only field kept
    assert q1.params["spice_model"] == "models/irlml6344.lib"
    assert q1.params["spice_subckt"] == "IRLML6344"
    assert q1.params["Vendor"] == "Infineon"
    assert q1.params["lib_id"] == "Transistor_FET:IRLML6344"
    assert q1.params["kind"] == "mosfet"
    assert b.component("J1").params["current_rating_a"] == 3.0   # from the sub-sheet
    syms = load_schematic(syn.with_suffix(".kicad_sch"))
    assert set(syms) == {"Q1", "J1"}                         # power symbols skipped


# ---------------------------------------------------------------- real boards

# name -> (pcb file, expected counts). Counts are regression values from the files;
# tracks are >= because arcs are split into chords.
REAL = {
    "ecc83_kicad7": ("ecc83-pp.kicad_pcb",
                     dict(components=15, copper=2, nets=13, tracks=59, vias=0, zones=1)),
    "pic_programmer_kicad6": ("pic_programmer.kicad_pcb.gz",
                              dict(components=63, copper=2, nets=111, tracks=370, vias=6, zones=1)),
    "tinytapeout_demo": ("tinytapeout-demo.kicad_pcb.gz",
                         dict(components=309, copper=4, nets=114, tracks=2143, vias=405, zones=104)),
    "royalblue54l_feather": ("RoyalBlue54L-Feather.kicad_pcb.gz",
                             dict(components=71, copper=8, nets=95, tracks=943, vias=183, zones=298)),
}


@pytest.fixture(scope="module", params=sorted(REAL))
def real(request):
    name = request.param
    fname, expected = REAL[name]
    path = BOARDS / name / fname
    if not path.exists():
        pytest.skip(f"{path} missing")
    return name, load_project(path), expected


def _near_outline(p, poly, tol):
    """Inside, or within `tol` of an edge (edge-connector / castellated pads sit on the edge)."""
    if point_in_polygon(p, poly):
        return True
    for a, b in zip(poly, poly[1:] + poly[:1]):
        ax, ay, bx, by = *a, *b
        L2 = (bx - ax) ** 2 + (by - ay) ** 2 or 1e-12
        t = max(0, min(1, ((p[0] - ax) * (bx - ax) + (p[1] - ay) * (by - ay)) / L2))
        if math.dist(p, (ax + t * (bx - ax), ay + t * (by - ay))) <= tol:
            return True
    return False


def test_real_counts(real):
    name, b, exp = real
    assert len(b.components) == exp["components"]
    assert len(b.copper_layers()) == exp["copper"]
    assert len(b.nets) == exp["nets"]
    assert len(b.tracks) >= exp["tracks"]
    assert len(b.vias) == exp["vias"]
    assert len(b.zones) == exp["zones"]
    assert len(b.pads) >= len(b.components)


def test_real_stackup(real):
    _, b, _ = real
    assert 1.0 < b.thickness_mm() < 2.0
    kinds = [l.kind for l in b.stackup]
    assert kinds[0] == kinds[-1] == "copper"
    assert all(a != c for a, c in zip(kinds, kinds[1:]))      # interleaved
    assert all(l.thickness_mm > 0 for l in b.stackup)


def test_real_geometry_inside_outline(real):
    _, b, _ = real
    assert len(b.outline) >= 4 and abs(polygon_area(b.outline)) > 100
    for c in b.components:
        assert _near_outline(c.at, b.outline, 5.0), c.ref
    for p in b.pads:
        assert _near_outline(p.at, b.outline, max(p.size)), (p.ref, p.pin)
    for v in b.vias:
        assert point_in_polygon(v.at, b.outline)
    for t in b.tracks:
        assert _near_outline(t.start, b.outline, 0.5) and _near_outline(t.end, b.outline, 0.5)


def test_real_layers_and_nets_consistent(real):
    _, b, _ = real
    cu = {l.name for l in b.copper_layers()}
    nets = set(b.nets)
    for t in b.tracks:
        assert t.layer in cu and t.width_mm > 0 and t.net in nets
    for v in b.vias:
        assert set(v.layers) <= cu and v.diameter_mm > 0 and v.drill_mm > 0
    for z in b.zones:
        assert z.layer in cu and len(z.outline) >= 3
    for p in b.pads:
        assert p.layers and set(p.layers) <= cu
        assert p.net == "" or p.net in nets
    # most pads are on a net, and every component's pins map to real nets
    assert sum(1 for p in b.pads if p.net) >= 0.9 * len(b.pads)
    for c in b.components:
        assert all(n == "" or n in nets for n in c.pins.values())


def test_real_pads_match_track_nets(real):
    """Track endpoints that land on a pad carry the pad's net (validates pad placement,
    including footprint rotation and bottom-side mirroring)."""
    _, b, _ = real
    by_layer: dict[str, list] = {}
    for p in b.pads:
        for l in p.layers:
            by_layer.setdefault(l, []).append(p)
    hits = same = 0
    for t in b.tracks:
        for e in (t.start, t.end):
            for p in by_layer.get(t.layer, []):
                if abs(e[0] - p.at[0]) <= p.size[0] / 2 + 1e-3 and abs(e[1] - p.at[1]) <= p.size[1] / 2 + 1e-3:
                    hits += 1
                    same += t.net == p.net
    assert hits > 20
    assert same / hits > 0.99


def test_real_params(real):
    _, b, _ = real
    kinds = {c.params["kind"] for c in b.components}
    assert kinds & {"resistor", "capacitor"}
    for c in b.components:
        if c.params["kind"] == "resistor" and "resistance_ohm" in c.params:
            assert 0 <= c.params["resistance_ohm"] < 1e8
        if c.params["kind"] == "capacitor" and "capacitance_f" in c.params:
            assert 0 < c.params["capacitance_f"] < 1
    parsed = [c for c in b.components if c.params["kind"] in ("resistor", "capacitor")]
    assert sum(1 for c in parsed if {"resistance_ohm", "capacitance_f"} & set(c.params)) >= 0.8 * len(parsed)


def test_real_round_trip(real):
    _, b, _ = real
    text = json.dumps(to_dict(b))
    b2 = board_from_json(text)
    assert to_dict(b2) == to_dict(b)
    assert isinstance(b2.vias[0].layers if b2.vias else ("", ""), tuple)


def test_known_parts():
    """Spot checks against the real designs' schematics."""
    pic = load_project(BOARDS / "pic_programmer_kicad6" / "pic_programmer.kicad_pcb.gz")
    assert pic.component("U3").value == "7805"
    assert pic.component("U3").params["kind"] == "regulator_linear"
    assert pic.component("Q1").params["kind"] == "bjt"
    tt = load_project(BOARDS / "tinytapeout_demo" / "tinytapeout-demo.kicad_pcb.gz")
    assert tt.component("U6").params["mcu_part"] == "RP2040"
    assert tt.component("C21").params["capacitance_f"] == pytest.approx(10e-6)
    assert tt.component("C21").params["MPN"] == "CL10A106MP8NNNC"    # custom field kept
    rb = load_project(BOARDS / "royalblue54l_feather" / "RoyalBlue54L-Feather.kicad_pcb.gz")
    assert rb.component("R5").params["resistance_ohm"] == 10e3          # value "10kR"
    assert len(rb.copper_layers()) == 8
