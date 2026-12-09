"""Shared data model for every boardsim simulation.

Units (everywhere, no exceptions):
  geometry  -> millimetres (mm), board coordinates, +x right, +y DOWN (KiCad convention)
  thickness -> mm (copper thickness too: 1 oz = 0.035 mm)
  voltage V, current A, power W, resistance ohm, temperature degC, time s
  thermal conductivity W/(m*K), electrical conductivity S/m

Every simulation module exposes:
  run(board: Board, load: LoadCase, options: dict | None = None) -> SimResult
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields, is_dataclass
from typing import Any, Literal, get_args, get_origin, get_type_hints

Point = tuple[float, float]

COPPER_CONDUCTIVITY_S_M = 5.8e7      # annealed copper at 20 degC
COPPER_TEMP_COEFF_PER_C = 0.00393    # resistance rise per degC
COPPER_K_W_MK = 385.0
FR4_K_INPLANE_W_MK = 0.8             # through-plane ~0.3
FR4_K_THROUGH_W_MK = 0.3
OZ_TO_MM = 0.0347


@dataclass
class Layer:
    name: str                                   # "F.Cu", "In1.Cu", "B.Cu", or dielectric name
    kind: Literal["copper", "dielectric"]
    thickness_mm: float
    k_w_mk: float | None = None                 # thermal conductivity override
    # dielectric anisotropy: in-plane conductivity override
    k_inplane_w_mk: float | None = None


@dataclass
class Track:
    layer: str
    start: Point
    end: Point
    width_mm: float
    net: str


@dataclass
class Via:
    at: Point
    drill_mm: float
    diameter_mm: float
    net: str
    layers: tuple[str, str] = ("F.Cu", "B.Cu")  # span (through-hole by default)
    plating_mm: float = 0.025                   # barrel wall thickness (IPC class 2 ~ 20-25 um)


@dataclass
class Zone:
    """A filled copper pour. `outline` is the filled polygon; `holes` are cut-outs."""
    layer: str
    net: str
    outline: list[Point]
    holes: list[list[Point]] = field(default_factory=list)


@dataclass
class Pad:
    ref: str                                    # component reference, e.g. "Q3"
    pin: str                                    # pin number/name, e.g. "2"
    net: str
    at: Point                                   # absolute board position
    size: Point                                 # (w, h) mm, axis-aligned after rotation
    layers: list[str] = field(default_factory=lambda: ["F.Cu"])
    drill_mm: float | None = None               # through-hole if set
    shape: str = "rect"


@dataclass
class Component:
    ref: str
    value: str = ""
    footprint: str = ""
    at: Point = (0.0, 0.0)
    rotation_deg: float = 0.0
    side: Literal["top", "bottom"] = "top"
    pins: dict[str, str] = field(default_factory=dict)   # pin -> net
    # Free-form engineering parameters. Well-known keys (all optional):
    #  kind: "resistor"|"capacitor"|"inductor"|"diode"|"mosfet"|"bjt"|"regulator_linear"|
    #        "regulator_buck"|"mcu"|"ic"|"connector"|"led"|"fuse"|"other"
    #  resistance_ohm, capacitance_f, inductance_h, rds_on_ohm (25 degC), rds_on_tc (per degC),
    #  vf_v, theta_ja_c_w, theta_jc_c_w, theta_jb_c_w, tj_max_c, package, body_size_mm (w,h),
    #  quiescent_a, efficiency, power_w (fixed dissipation), spice_model (text or path),
    #  spice_subckt (name), mcu_part (e.g. "STM32G474RE"), current_rating_a
    params: dict[str, Any] = field(default_factory=dict)


@dataclass
class Board:
    name: str
    outline: list[Point]                        # board edge polygon
    stackup: list[Layer]                        # top to bottom, copper and dielectric interleaved
    components: list[Component] = field(default_factory=list)
    pads: list[Pad] = field(default_factory=list)
    tracks: list[Track] = field(default_factory=list)
    vias: list[Via] = field(default_factory=list)
    zones: list[Zone] = field(default_factory=list)
    nets: list[str] = field(default_factory=list)
    source: str = ""                            # where it came from (file path / URL)
    outline_holes: list[list[Point]] = field(default_factory=list)  # interior board cut-outs

    def copper_layers(self) -> list[Layer]:
        return [l for l in self.stackup if l.kind == "copper"]

    def component(self, ref: str) -> Component:
        for c in self.components:
            if c.ref == ref:
                return c
        raise KeyError(ref)

    def thickness_mm(self) -> float:
        return sum(l.thickness_mm for l in self.stackup)


@dataclass
class Supply:
    net: str                                    # positive net, e.g. "+24V"
    voltage_v: float
    ground_net: str = "GND"
    at: str | None = None                       # "REF.PIN" where the supply connects (e.g. "J1.1")
    ground_at: str | None = None
    current_limit_a: float | None = None


@dataclass
class Load:
    """A current or power drawn between two points of the board.

    Endpoints are "REF.PIN" strings (e.g. "J2.1") or net names. Give exactly one of
    current_a, resistance_ohm or power_w.
    """
    name: str
    source: str
    sink: str
    current_a: float | None = None
    resistance_ohm: float | None = None
    power_w: float | None = None


@dataclass
class Enclosure:
    inner_size_mm: tuple[float, float, float]   # (x, y, z) internal dimensions
    wall_mm: float = 2.0
    material: str = "PETG"                      # key into materials database
    vents_area_mm2: float = 0.0                 # 0 = sealed
    mounting: Literal["standoffs", "flush"] = "standoffs"


@dataclass
class FirmwareSpec:
    elf: str | None = None                      # path to a built ELF
    source_dir: str | None = None               # or sources to build
    mcu: str | None = None                      # e.g. "STM32G0B1", "nRF52840"
    run_s: float = 1.0                          # emulated time
    adc_pins: dict[str, str] = field(default_factory=dict)  # MCU pin -> board net it measures
    expect_uart: list[str] = field(default_factory=list)    # lines that must appear


@dataclass
class LoadCase:
    name: str = "default"
    ambient_c: float = 25.0
    airflow_m_s: float = 0.0                    # 0 = still air (natural convection)
    supplies: list[Supply] = field(default_factory=list)
    loads: list[Load] = field(default_factory=list)
    # per-component overrides, e.g. {"Q3": {"power_w": 1.2}, "U1": {"current_a": 0.05}}
    overrides: dict[str, dict[str, Any]] = field(default_factory=dict)
    # known per-component dissipation (W), filled by Power/Circuit and consumed by Heat
    dissipation_w: dict[str, float] = field(default_factory=dict)
    # known component temperatures (degC), filled by Heat and consumed by Power/Circuit
    temperatures_c: dict[str, float] = field(default_factory=dict)
    enclosure: Enclosure | None = None
    firmware: FirmwareSpec | None = None
    # node voltages (net -> V) from the circuit sim, consumed by Firmware
    net_voltages_v: dict[str, float] = field(default_factory=dict)


Severity = Literal["info", "warning", "error"]


@dataclass
class Finding:
    severity: Severity
    where: str                                  # "Q3", "via at (12.1, 4.0)", "net +5V"
    message: str
    value: float | None = None
    limit: float | None = None
    unit: str = ""


@dataclass
class SimResult:
    sim: str                                    # "power"|"copper"|"circuit"|"heat"|"firmware"|"case"
    ok: bool                                    # False if any error finding or the engine failed
    summary: str                                # one or two plain sentences for a human
    findings: list[Finding] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)   # sim-specific numbers (JSON-safe)
    assumptions: list[str] = field(default_factory=list)
    uncertainty: str = ""                       # e.g. "+/-15 degC on junction temps"
    engine: dict[str, str] = field(default_factory=dict) # tool names and versions
    runtime_s: float = 0.0

    def to_json(self) -> str:
        return json.dumps(to_dict(self), indent=2)


# ---------------------------------------------------------------- JSON helpers

def to_dict(obj: Any) -> Any:
    if is_dataclass(obj):
        return {k: to_dict(v) for k, v in asdict(obj).items()}
    if isinstance(obj, (list, tuple)):
        return [to_dict(v) for v in obj]
    if isinstance(obj, dict):
        return {k: to_dict(v) for k, v in obj.items()}
    return obj


def from_dict(cls: type, data: Any) -> Any:
    """Rebuild a dataclass tree from to_dict() output (tolerant of missing optional keys)."""
    if data is None:
        return None
    if is_dataclass(cls):
        hints = get_type_hints(cls)
        kwargs = {}
        for f in fields(cls):
            if f.name in data:
                kwargs[f.name] = _coerce(hints[f.name], data[f.name])
        return cls(**kwargs)
    return data


def _coerce(tp: Any, value: Any) -> Any:
    if value is None:
        return None
    origin = get_origin(tp)
    args = get_args(tp)
    if is_dataclass(tp):
        return from_dict(tp, value)
    if origin is list and args:
        return [_coerce(args[0], v) for v in value]
    if origin is tuple:
        return tuple(value)
    if origin is dict and len(args) == 2:
        return {k: _coerce(args[1], v) for k, v in value.items()}
    if args and type(None) in args:                      # Optional[X] / X | None
        inner = [a for a in args if a is not type(None)]
        if len(inner) == 1:
            return _coerce(inner[0], value)
    return value


def board_from_json(text: str) -> Board:
    return from_dict(Board, json.loads(text))


def load_case_from_json(text: str) -> LoadCase:
    return from_dict(LoadCase, json.loads(text))
