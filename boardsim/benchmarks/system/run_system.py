"""End-to-end MEASURED benchmarks: TI motor-drive boards through Power -> Heat -> Copper.

Reusable functions (imported by ``tests/test_system.py`` and ``boardsim.benchmarks_report``)::

    available(board_id)                 -> bool      (is the converted TI design on disk?)
    list_points(board_id)               -> [Point]   (documented operating points with measurements)
    run_point(board_id, point, mode)    -> dict      (prediction vs measurement, one point)
    run_system(boards=None, fast=False) -> dict      (everything; what results.json holds)
    write_results(results, path)

Run ``python benchmarks/system/run_system.py [--fast] [--out results.json]``.

LICENCE: the converted TI layouts live in ``benchmarks/system/*/design/`` and are gitignored
(TI licence). This module only reads them from there and reports ``available() == False`` when
they are absent (``tools/fetch_and_convert.sh`` regenerates them). Nothing is copied elsewhere.

What is modelled (assumptions are repeated in every result's ``assumptions`` list)
----------------------------------------------------------------------------------
* The converted board is loaded with ``boardsim.io.kicad.load_pcb``; the stack-up and copper
  weights are replaced by the ones recorded in ``benchmark.json`` (the converter drops them).
* FETs: conduction loss I_rms^2 * Rds(on)(Tj) comes from boardsim's Power sim inside the coupled
  Power -> Heat iteration (``coupled.run_all``), so Rds(on) rises with the FET temperature.
  Rds(on)(25 C) is the datasheet typical value; the temperature coefficient is chosen so the
  datasheet's hot/cold ratio is reproduced (TI design guides use 1.6x at 120 C).
* Trapezoidal 6-step (010056, 01485, 00774): two FET positions carry the DC-link current
  I_dc at any time, so each FET's RMS current is I_dc/sqrt(3). Sinusoidal FOC (010956): each
  switch carries I_phase_rms/sqrt(2).
* Non-conduction FET loss (PWM switching, reverse recovery, body-diode freewheeling, dead time)
  is NOT in the documents. It is an ESTIMATE from datasheet Qrr/Vsd and an assumed edge time
  (``T_EDGE_NS``). It is zero at 100 % duty for the 6-step boards (only commutation edges). It
  is injected into Power through its switching term (a fixed per-part extra, see ``_extra_loss``).
* Shunts and the gate driver are fixed-power parts (I^2 R from the documented shunt value;
  driver from the guide where given, else an estimate from Qg*Vgs*fsw).
* Copper (DC-link pour I^2R) runs on the 6-step boards with the DC input applied at the bulk
  capacitor pads (the layouts have no named input terminal) and the load drawn at the drain pads
  of the high-side FETs, returned through the shunt pads. It is skipped on 010956 (the DC current
  is not documented). Its I^2R loss goes into a final Heat pass.
* Ambient: the stated one when there is one (010956: 28 C); otherwise 25 C. The thermal-image
  background temperature (24.6-30.2 C) is recorded as ``ambient_image_c`` and used for the
  *rise* comparison, so an unknown ambient shows up as a reported sensitivity, not a hidden fudge.
* Predicted FET temperature = hottest FET junction (Tj) from Heat; the measurement is the hottest
  pixel of a thermal image (package top surface). Tj - Ttop = P*psi_JT ~ 1-2 C: ignored.
* Cables on the power pads (heat sinking) and board orientation/enclosure are not modelled.

Two modes per point: ``predicted`` (the real prediction, losses from the models above) and
``loss_matched`` (diagnostic: the loss the models cannot explain is added to the FETs so that the
total equals the MEASURED board loss, then Heat is re-run). The difference between the two
separates "wrong loss" from "wrong heat transfer".
"""
from __future__ import annotations

import argparse
import copy
import gzip
import json
import math
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent

LFM_TO_M_S = 0.00508
T_EDGE_NS = 60.0           # assumed (tr + tf) of the PWM'd FET edges (not documented)
VSD_BODY_DIODE_V = 0.8     # assumed body-diode drop for freewheeling/dead-time loss
DEFAULT_AMBIENT_C = 25.0

#: documented tolerances. They are deliberately loose: the layouts are fine, but the loss split and
#: ambient are not documented (see module docstring and JOURNAL.md).
TOLERANCE_RISE_FRAC = 0.30       # |predicted rise - measured rise| / measured rise
TOLERANCE_LOSS_FRAC = 0.30       # |predicted total loss - measured board loss| / measured

# --------------------------------------------------------------------------------- board configs
# fet: Rds(on) 25 C (ohm, one FET), hot (factor, at degC) from datasheet/design guide,
#      theta_jb/theta_jc (C/W) of the package as modelled, n_fets_in_part (2 = half-bridge block),
#      n_parallel = identical parts in parallel per switch position.
CONFIGS: dict[str, dict[str, Any]] = {
    "tida-010056": dict(
        design="TIDA-010056.kicad_pcb.gz", topology="6step",
        fet_refs=["Q1", "Q2", "Q3", "Q4", "Q5", "Q6"],
        fet=dict(part="CSD19536KTT", rds25=2.0e-3, hot=(1.6, 120.0), theta_jb=0.4, theta_jc=None,
                 n_fets_in_part=1, n_parallel=1, qrr_nc=548.0,
                 note="theta_jb = RthJC(tab) 0.4 C/W: the D2PAK tab is soldered to the top pour"),
        shunts={"R24": 1.0e-3, "R25": 1.0e-3},       # each carries I_dc/2 (two in parallel = 0.5 mohm)
        driver=dict(ref="U1", power_w=0.551, note="TIDUEQ9A p.10 Eq.5-9 (VM 15 V, 20 kHz)",
                    theta_jb=7.1),
        copper=dict(supply="C2.1", ground="C2.2", loads_from=["Q1.2", "Q2.2", "Q3.2"],
                    loads_to=["R24.1", "R25.1"]),
        pwm_khz=20.0, vdc_net="VDC"),
    "tida-01485": dict(
        design="TIDA-01485.kicad_pcb.gz", topology="6step",
        fet_refs=["U1", "U2", "U3"],
        fet=dict(part="CSD88599Q5DC", rds25=1.7e-3, hot=(1.6, 120.0), theta_jb=1.1, theta_jc=2.1,
                 n_fets_in_part=2, n_parallel=1, qrr_nc=172.0,
                 note="half-bridge block modelled as one part with 2 x Rds(on) (HS and LS conduct in "
                      "different thirds of the period); theta_jb = RthJC(VIN pin) 1.1, theta_jc = top 2.1"),
        shunts={"R13": 2.0e-3, "R15": 2.0e-3},       # ASSUMPTION: 2 mohm each (part CSNL2512FT2L00), parallel
        driver=dict(ref="U8", power_w=0.30, note="ESTIMATE (not in the guide): 6*Qg*Vgs*fsw + quiescent",
                    theta_jb=9.2),
        copper=dict(supply="C15.1", ground="C15.2", loads_from=["U1.27", "U2.27", "U3.27"],
                    loads_to=["R13.2", "R15.2"]),
        pwm_khz=20.0, vdc_net="PVDD"),
    "tida-010956": dict(
        design="TIDA-010956.kicad_pcb.gz", topology="foc",
        fet_refs=[f"Q{i}" for i in range(1, 13)],
        fet=dict(part="NTMTSC1D6N10MC", rds25=1.42e-3, hot=(2.5 / 1.42, 125.0), theta_jb=0.5,
                 theta_jc=None, n_fets_in_part=1, n_parallel=2, qrr_nc=100.0,
                 note="ASSUMPTION: theta_jb 0.5 C/W (onsemi datasheet not fetched); Qrr 100 nC assumed"),
        shunts={}, driver=dict(ref=None, power_w=0.0, note="three DRV8162 not modelled"),
        copper=None, pwm_khz=16.0, vdc_net="Vin", dead_time_ns=370.0),
    "tida-00774": dict(
        design="TIDA-00774.kicad_pcb.gz", topology="6step",
        fet_refs=["U1", "U2", "U3", "U4", "U6", "U7"],
        fet=dict(part="CSD88584Q5DC", rds25=0.68e-3, hot=(1.6, 120.0), theta_jb=1.1, theta_jc=2.1,
                 n_fets_in_part=2, n_parallel=2, qrr_nc=34.0,
                 note="2 blocks in parallel per phase; each block = 2 FETs (HS+LS)"),
        shunts={"R13": 1.0e-3, "R15": 1.0e-3},       # guide p.8: 0.5 mohm total sense resistance
        driver=dict(ref="U8", power_w=0.40, note="ESTIMATE: 12*Qg(137 nC)*12 V*20 kHz + quiescent",
                    theta_jb=9.9),
        copper=dict(supply="C14.1", ground="C14.2",
                    loads_from=["U1.27", "U2.27", "U3.27", "U4.27", "U6.27", "U7.27"],
                    loads_to=["R13.2", "R15.2"]),
        pwm_khz=20.0, vdc_net="PVDD"),
}
ORDER = ["tida-010056", "tida-01485", "tida-010956", "tida-00774"]
GATE_DRIVER_NOTE = "gate-driver power from the design guide where given, else an estimate"


# --------------------------------------------------------------------------------- data access

def board_dir(board_id: str) -> Path:
    return HERE / board_id


def design_path(board_id: str) -> Path:
    return board_dir(board_id) / "design" / CONFIGS[board_id]["design"]


def available(board_id: str) -> bool:
    """True when the (gitignored, TI-licensed) converted design is on disk."""
    return design_path(board_id).is_file()


def load_benchmark(board_id: str) -> dict:
    return json.loads((board_dir(board_id) / "benchmark.json").read_text())


# --------------------------------------------------------------------------------- stack-up

def stackup_from_benchmark(bj: dict, copper_names: list[str]):
    """Layers from benchmark.json ``board.stackup`` (copper um, dielectric mil).

    Where the JSON gives no dielectric heights (01485, 00774: only the fab drawing's copper), the
    finished thickness is split 0.4 mm outer / remainder-equally inner (documented assumption).
    """
    from boardsim.model import Layer
    st = bj["board"]["stackup"]
    cu = [x for x in st["layers"] if "cu_um" in x]
    di = [x for x in st["layers"] if "mil" in x]
    if len(cu) != len(copper_names):
        raise ValueError(f"stack-up has {len(cu)} copper layers, board has {len(copper_names)}")
    cu_t = [x["cu_um"] / 1000.0 for x in cu]
    if len(di) == len(cu) - 1:
        d_t = [x["mil"] * 0.0254 for x in di]
    else:
        total = st.get("finished_thickness_mm") or 1.6
        rest = total - sum(cu_t)
        n = len(cu) - 1
        outer = 0.4 if n >= 3 else rest / n
        d_t = [outer] + [(rest - 2 * outer) / max(n - 2, 1)] * (n - 2) + [outer] if n >= 3 else [rest / n] * n
    layers = []
    for i, name in enumerate(copper_names):
        layers.append(Layer(name, "copper", cu_t[i]))
        if i < len(d_t):
            layers.append(Layer(f"dielectric {i + 1}", "dielectric", d_t[i]))
    return layers


def load_board(board_id: str):
    """The converted design with its true stack-up applied. Raises FileNotFoundError if absent."""
    from boardsim.io.kicad import load_pcb
    p = design_path(board_id)
    if not p.is_file():
        raise FileNotFoundError(f"{p} not found (TI design files are not in git; run "
                                "benchmarks/system/tools/fetch_and_convert.sh)")
    b = load_pcb(p)
    bj = load_benchmark(board_id)
    b.stackup = stackup_from_benchmark(bj, [l.name for l in b.copper_layers()])
    return b


# --------------------------------------------------------------------------------- points

def _interp(rows: list[list[float]], x: float, xi: int, yi: int) -> tuple[float, bool]:
    """Linear interpolation of column yi against column xi; (value, extrapolated?)."""
    rows = sorted(rows, key=lambda r: r[xi])
    xs = [r[xi] for r in rows]
    ys = [r[yi] for r in rows]
    if x <= xs[0]:
        i = 0
    elif x >= xs[-1]:
        i = len(xs) - 2
    else:
        i = max(j for j in range(len(xs) - 1) if xs[j] <= x)
    y = ys[i] + (ys[i + 1] - ys[i]) * (x - xs[i]) / (xs[i + 1] - xs[i])
    return y, not (xs[0] <= x <= xs[-1])


def _loss_table(bj: dict, ids: list[str]) -> list[list[float]] | None:
    """[i_winding_rms, loss_W] rows from the first available efficiency table in ``ids``."""
    for m in bj["measurements"]:
        if m["id"] in ids:
            cols = m["results"]["columns"]
            rows = m["results"]["rows"]
            ir = cols.index("i_winding_rms_A")
            if "loss_W" in cols:
                li = cols.index("loss_W")
                return [[r[ir], r[li]] for r in rows], m["id"], m["source"]
            pi, po = cols.index("p_in_W"), cols.index("p_out_W")
            return [[r[ir], r[pi] - r[po]] for r in rows if r[pi] > r[po]], m["id"], m["source"]
    return None


def measured_loss(bj: dict, i_rms: float, duty: float, lfm: float) -> dict | None:
    """Measured whole-board loss at (i_rms, duty, airflow), interpolated from the guide's tables."""
    bid = bj["id"]
    d = round(duty * 100)
    if bid == "tida-010056":
        ids = [f"efficiency_{d}pct"]
    elif bid == "tida-01485":
        ids = [f"efficiency_{d}pct_{'0LFM' if lfm < 150 else '300LFM'}"]
    elif bid == "tida-00774":
        ids = [f"efficiency_{d}pct_no_hs", "efficiency_85pct_no_hs" if d < 100 else "efficiency_100pct_no_hs"]
    else:
        return None
    t = _loss_table(bj, ids)
    if t is None:
        return None
    rows, tid, src = t
    v, extrap = _interp(rows, i_rms, 0, 1)
    return {"loss_w": round(v, 3), "table": tid, "source": src, "extrapolated": extrap,
            "exact_table_match": tid in ids[:1]}


def list_points(board_id: str) -> list[dict]:
    """Documented operating points that have a measured FET temperature (no heat sink)."""
    bj = load_benchmark(board_id)
    pts: list[dict] = []
    if board_id == "tida-010056":
        for m in bj["measurements"]:
            if m["id"] in ("load_100pct", "load_95pct"):
                c = m["conditions"]
                pts.append(dict(id=m["id"], vin=c["vin_V"], idc=c["idc_A"], i_rms=c["i_winding_rms_A"],
                                duty=c["duty"], airflow_lfm=0.0, pwm_khz=20.0,
                                measured_fet_c=m["results"]["max_fet_temp_C_thermal_image"],
                                measured_fet_table_c=m["results"]["max_fet_temp_C_table"],
                                ambient_image_c=m["results"]["image_spot_temps_C"]["off-board/background"],
                                ambient_c=None, source=f"{m['source']['table']} p.{m['source']['page']}, "
                                f"{m['source']['figure']}"))
    elif board_id == "tida-01485":
        m = next(x for x in bj["measurements"] if x["id"] == "load_sweep_summary")
        cols = m["results"]["columns"]
        for k, r in enumerate(m["results"]["rows"]):
            row = dict(zip(cols, r))
            if row["heat_sink"]:
                continue
            pts.append(dict(id=f"sweep_{k}_{round(row['duty'] * 100)}pct_{int(row['airflow_LFM'])}LFM",
                            vin=36.0, idc=row["idc_A"], i_rms=row["i_winding_rms_A"], duty=row["duty"],
                            airflow_lfm=float(row["airflow_LFM"]), pwm_khz=20.0,
                            measured_fet_c=row["max_fet_temp_C"], measured_fet_table_c=row["max_fet_temp_C"],
                            ambient_image_c=24.6, ambient_c=None,
                            source=f"Table 8 p.29 (thermal image background {24.6} C, Fig.27)"))
    elif board_id == "tida-010956":
        m = next(x for x in bj["measurements"] if x["id"] == "thermal_26A")
        c = m["conditions"]
        pts.append(dict(id="thermal_26A", vin=c["vin_V"], idc=None, i_rms=c["i_phase_rms_A"], duty=None,
                        airflow_lfm=0.0, pwm_khz=c["pwm_kHz"], measured_fet_c=m["results"]["mosfet_hotspot_C"],
                        measured_fet_table_c=m["results"]["mosfet_hotspot_C"], ambient_image_c=c["ambient_C"],
                        ambient_c=c["ambient_C"], source=f"Fig.3-29 p.24, stated ambient {c['ambient_C']} C"))
    elif board_id == "tida-00774":
        for m in bj["measurements"]:
            if m["id"] in ("load_100pct_no_hs", "load_90pct_no_hs"):
                c = m["conditions"]
                pts.append(dict(id=m["id"], vin=c["vin_V"], idc=c["idc_A"], i_rms=c["i_winding_rms_A"],
                                duty=c["duty"], airflow_lfm=0.0, pwm_khz=20.0,
                                measured_fet_c=m["results"]["max_fet_temp_C"],
                                measured_fet_table_c=m["results"]["max_fet_temp_C"],
                                ambient_image_c=m["results"]["image_spot_temps_C"]["background"],
                                ambient_c=None, source=f"{m['source']['table']} p.{m['source']['page']}, "
                                f"{m['source']['figure']}"))
    for p in pts:
        if p["ambient_c"] is None:
            p["ambient_c"] = DEFAULT_AMBIENT_C
            p["ambient_assumed"] = True
        else:
            p["ambient_assumed"] = False
    return pts


# --------------------------------------------------------------------------------- loss models

def _fet_current_rms(cfg: dict, pt: dict) -> float:
    """RMS current through one *part* of a switch position."""
    n_par = cfg["fet"]["n_parallel"]
    if cfg["topology"] == "6step":
        return pt["idc"] / math.sqrt(3.0) / n_par
    return pt["i_rms"] / math.sqrt(2.0) / n_par


def _extra_loss(cfg: dict, pt: dict, is_hs: bool) -> tuple[float, dict]:
    """Non-conduction loss (W) of one FET part: PWM edges + Qrr + body-diode freewheel / dead time.

    ESTIMATE, see module docstring. Returns (watts, breakdown)."""
    f = pt["pwm_khz"] * 1e3
    v = pt["vin"]
    fet = cfg["fet"]
    n_par = fet["n_parallel"]
    n_in = fet["n_fets_in_part"]
    out = {"edges_w": 0.0, "qrr_w": 0.0, "diode_w": 0.0}
    if cfg["topology"] == "6step":
        duty = pt["duty"]
        if duty >= 0.9999:
            return 0.0, out
        i = pt["idc"]
        # the PWM'd high-side FET of the conducting phase is active 1/3 of the time
        hs_share = 1.0 / 3.0
        edges = 0.5 * v * i * (T_EDGE_NS * 1e-9) * f * hs_share
        qrr = fet["qrr_nc"] * 1e-9 * v * f * hs_share
        diode = VSD_BODY_DIODE_V * i * (1.0 - duty) * (1.0 / 3.0)
        # a half-bridge block holds one HS and one LS FET, discrete parts hold one of them
        if n_in == 2:
            out = {"edges_w": edges, "qrr_w": qrr, "diode_w": diode}
        elif is_hs:
            out = {"edges_w": edges, "qrr_w": qrr, "diode_w": 0.0}
        else:
            out = {"edges_w": 0.0, "qrr_w": 0.0, "diode_w": diode}
    else:  # sinusoidal FOC: every leg hard-switches once per cycle half, dead-time diode conduction
        ipk = pt["i_rms"] * math.sqrt(2.0)
        iavg = 2.0 / math.pi * ipk
        leg_edges = (1.0 / math.pi) * v * ipk * (T_EDGE_NS * 1e-9) * f
        leg_qrr = fet["qrr_nc"] * 1e-9 * v * f * 0.5
        leg_diode = VSD_BODY_DIODE_V * iavg * 2.0 * cfg.get("dead_time_ns", 200.0) * 1e-9 * f
        out = {"edges_w": leg_edges / 4.0, "qrr_w": leg_qrr / 4.0, "diode_w": leg_diode / 4.0}
    tot = sum(out.values()) / n_par
    return tot, {k: v_ / n_par for k, v_ in out.items()}


def _hs_refs(board, cfg: dict) -> set[str]:
    """FET refs whose pins touch the DC-link net (high side)."""
    net = cfg["vdc_net"]
    return {r for r in cfg["fet_refs"] if net in board.component(r).pins.values()}


# --------------------------------------------------------------------------------- build a case

def build_case(board_id: str, pt: dict, extra_per_fet_w: float = 0.0):
    """Board + LoadCase + run options for one operating point. ``extra_per_fet_w`` is the
    ``loss_matched`` residual added to every FET part."""
    from boardsim.model import Load, LoadCase, Supply
    cfg = CONFIGS[board_id]
    board = load_board(board_id)
    fet = cfg["fet"]
    tc = (fet["hot"][0] - 1.0) / (fet["hot"][1] - 25.0)
    i_part = _fet_current_rms(cfg, pt)
    hs = _hs_refs(board, cfg)
    overrides: dict[str, dict] = {}
    extras: dict[str, dict] = {}
    notes: list[str] = []
    for ref in cfg["fet_refs"]:
        c = board.component(ref)
        c.params.update(kind="mosfet", rds_on_ohm=fet["rds25"] * fet["n_fets_in_part"],
                        rds_on_tc=tc, theta_jb_c_w=fet["theta_jb"])
        if fet.get("theta_jc"):
            c.params["theta_jc_c_w"] = fet["theta_jc"]
        overrides[ref] = {"current_a": i_part, "duty": 1.0}
        extra, brk = _extra_loss(cfg, pt, ref in hs)
        extra += extra_per_fet_w
        if extra > 0:
            # inject a fixed extra power through Power's switching term: 0.5*v*i*(tr+tf)*f = extra
            extras[ref] = {"v_v": 1.0, "f_sw_hz": 1.0, "t_rise_s": 2.0 * extra / i_part, "t_fall_s": 0.0}
        extras.setdefault("_breakdown", {})[ref] = {**brk, "residual_w": extra_per_fet_w}
    for ref, r in cfg["shunts"].items():
        c = board.component(ref)
        i_sh = (pt["idc"] / len(cfg["shunts"])) if pt.get("idc") else 0.0
        c.params.update(kind="resistor", resistance_ohm=r, power_w=i_sh ** 2 * r)
    d = cfg["driver"]
    if d.get("ref"):
        c = board.component(d["ref"])
        c.params.update(kind="ic", power_w=d["power_w"], theta_jb_c_w=d["theta_jb"])
    ambient = pt["ambient_c"]
    load = LoadCase(name=f"{board_id}/{pt['id']}", ambient_c=ambient,
                    airflow_m_s=pt["airflow_lfm"] * LFM_TO_M_S, overrides=overrides)
    sims = ["power", "heat"]
    if cfg["copper"] and pt.get("idc"):
        cu = cfg["copper"]
        gnd = "GND"
        vdc = cfg["vdc_net"]
        load.supplies = [Supply(vdc, pt["vin"], gnd, at=cu["supply"], ground_at=cu["ground"])]
        n_src, n_snk = len(cu["loads_from"]), len(cu["loads_to"])
        for k, src in enumerate(cu["loads_from"]):
            snk = cu["loads_to"][k % n_snk]
            load.loads.append(Load(f"dc_link_{k}", src, snk, current_a=pt["idc"] / n_src))
        sims.append("copper")
        # each sink must receive idc/n_snk; the round-robin above gives idc/n_src per source, and
        # n_src/n_snk sources per sink -> exactly idc/n_snk when n_src is a multiple of n_snk.
        if n_src % n_snk:
            notes.append("source/sink counts not divisible: sink currents are only approximately equal")
    options = {"sims": sims, "max_iter": 12, "tol_c": 0.25,
               "power": {"switching": {k: v for k, v in extras.items() if not k.startswith("_")}},
               "heat": {"cell_mm": 1.5, "orientation": "horizontal"},
               "copper": {"cell_mm": 0.5}}
    meta = {"breakdown": extras.get("_breakdown", {}), "i_part_rms_a": i_part, "rds_tc_per_c": tc,
            "hs_refs": sorted(hs), "notes": notes}
    return board, load, options, meta


# --------------------------------------------------------------------------------- run

def _summarise(results: dict, cfg: dict) -> dict:
    heat = results.get("heat")
    ov = results["overall"].data
    comps = (heat.data.get("components") if heat is not None else None) or {}
    fets = {r: comps[r] for r in cfg["fet_refs"] if r in comps}
    tj = {r: c["tj_c"] for r, c in fets.items()}
    top = {r: c["case_top_c"] for r, c in fets.items() if c.get("case_top_c") is not None}
    hot = max(tj, key=tj.get) if tj else None
    surf = top if top else tj
    diss = ov.get("dissipation_w", {})
    fet_loss = sum(diss.get(r, 0.0) for r in cfg["fet_refs"])
    return {
        "ok": all(ov.get("sim_ok", {}).values()) if ov.get("sim_ok") else False,
        "converged": ov.get("converged"), "iterations": ov.get("iterations"),
        "hottest_fet": hot,
        "pred_fet_tj_max_c": round(max(tj.values()), 2) if tj else None,
        "pred_fet_tj_mean_c": round(sum(tj.values()) / len(tj), 2) if tj else None,
        "pred_fet_surface_max_c": round(max(surf.values()), 2) if surf else None,
        "pred_board_max_c": round(heat.data["board_max_c"], 2) if heat is not None and heat.data.get("board_max_c") else None,
        "pred_fet_loss_w": round(fet_loss, 3),
        "pred_part_loss_w": round(sum(diss.values()), 3),
        "pred_copper_loss_w": round(float(ov.get("copper_loss_w", 0.0)), 4),
        "pred_total_loss_w": round(sum(diss.values()) + float(ov.get("copper_loss_w", 0.0)), 3),
        "sims_failed": ov.get("sims_failed"), "sims_skipped": ov.get("sims_skipped"),
        "runtime_s": round(results["overall"].runtime_s, 1),
    }


def _assumptions(cfg: dict, pt: dict, meta: dict) -> list[str]:
    a = [
        "Stack-up and copper weights from benchmark.json (converted layout lacks them).",
        f"FET {cfg['fet']['part']}: Rds(on) 25 C = {cfg['fet']['rds25'] * 1e3:g} mohm/FET, hot factor "
        f"{cfg['fet']['hot'][0]:.2f}x at {cfg['fet']['hot'][1]:g} C (tc {meta['rds_tc_per_c']:.4f}/C); "
        f"{cfg['fet']['note']}.",
        (f"Per-part RMS current I_dc/sqrt(3)/n_parallel = {meta['i_part_rms_a']:.2f} A (trapezoidal 6-step)"
         if cfg["topology"] == "6step" else
         f"Per-part RMS current I_phase/sqrt(2)/n_parallel = {meta['i_part_rms_a']:.2f} A (sinusoidal FOC)"),
        f"Non-conduction FET loss is an estimate (edge time {T_EDGE_NS:g} ns, Vsd {VSD_BODY_DIODE_V} V, "
        "datasheet Qrr); zero at 100 % duty on 6-step boards.",
        f"Gate driver: {cfg['driver']['note']}." if cfg["driver"].get("ref") else "Gate drivers not modelled.",
        "Copper: DC input applied at bulk-capacitor pads; load at HS drain pads, return via shunt pads."
        if cfg["copper"] else "Copper sim not run (DC-link current not documented for this board).",
        "Horizontal board, still air unless airflow stated, no heat sink, no cables, no enclosure.",
        "Predicted value is the hottest FET junction temperature (Heat); measured is a thermal-image "
        "package-top surface temperature.",
    ]
    if pt.get("ambient_assumed"):
        a.append(f"Ambient NOT documented: {DEFAULT_AMBIENT_C:g} C assumed; the thermal-image background "
                 f"was {pt['ambient_image_c']} C (used for the *rise* comparison).")
    else:
        a.append(f"Ambient stated in the source: {pt['ambient_c']:g} C.")
    return a


def run_point(board_id: str, pt: dict, mode: str = "predicted", residual_per_fet_w: float = 0.0,
              heat_cell_mm: float | None = None) -> dict:
    """Run Power -> Heat (+ Copper) for one point and compare with the measurement.

    ``mode`` is "predicted" or "loss_matched" (then ``residual_per_fet_w`` is added to every FET)."""
    from boardsim.coupled import run_all
    cfg = CONFIGS[board_id]
    board, load, options, meta = build_case(board_id, pt, residual_per_fet_w)
    if heat_cell_mm:
        options["heat"]["cell_mm"] = heat_cell_mm
    t0 = time.perf_counter()
    res = run_all(board, load, options)
    s = _summarise(res, cfg)
    s["wall_s"] = round(time.perf_counter() - t0, 1)
    amb_used = pt["ambient_c"]
    amb_img = pt["ambient_image_c"]
    meas = pt["measured_fet_c"]
    rise_meas = meas - amb_img                    # best-known ambient for the measurement
    pred = s["pred_fet_tj_max_c"]
    rise_pred = None if pred is None else pred - amb_used
    out = {
        "board": board_id, "point": pt["id"], "mode": mode, "source": pt["source"],
        "conditions": {k: pt[k] for k in ("vin", "idc", "i_rms", "duty", "airflow_lfm", "pwm_khz")},
        "ambient_used_c": amb_used, "ambient_assumed": pt["ambient_assumed"], "ambient_image_c": amb_img,
        "measured_fet_c": meas, "measured_rise_c": round(rise_meas, 2),
        "predicted_fet_c": pred,
        "predicted_rise_c": None if rise_pred is None else round(rise_pred, 2),
        "temp_error_c": None if pred is None else round(pred - meas, 2),
        "rise_error_frac": None if rise_pred is None else round(rise_pred / rise_meas - 1.0, 3),
        "tolerance_rise_frac": TOLERANCE_RISE_FRAC,
        "model_breakdown_w": meta["breakdown"], "result": s,
        "assumptions": _assumptions(cfg, pt, meta) + meta["notes"],
    }
    if pt.get("idc") is not None or board_id == "tida-010956":
        ml = measured_loss(load_benchmark(board_id), pt["i_rms"], pt["duty"] or 1.0, pt["airflow_lfm"])
        if ml:
            out["measured_loss"] = ml
            out["predicted_loss_w"] = s["pred_total_loss_w"]
            out["loss_error_frac"] = round(s["pred_total_loss_w"] / ml["loss_w"] - 1.0, 3)
    return out


def run_point_both(board_id: str, pt: dict, heat_cell_mm: float | None = None) -> dict:
    """``predicted`` run plus the ``loss_matched`` diagnostic (when a measured loss exists)."""
    pred = run_point(board_id, pt, "predicted", heat_cell_mm=heat_cell_mm)
    ml = pred.get("measured_loss")
    if ml:
        cfg = CONFIGS[board_id]
        resid = ml["loss_w"] - pred["result"]["pred_total_loss_w"]
        n = len(cfg["fet_refs"])
        if resid > 0:
            lm = run_point(board_id, pt, "loss_matched", resid / n, heat_cell_mm)
            lm["residual_loss_w"] = round(resid, 3)
            lm["residual_per_fet_part_w"] = round(resid / n, 4)
            pred["loss_matched"] = {k: lm[k] for k in ("predicted_fet_c", "predicted_rise_c", "temp_error_c",
                                                       "rise_error_frac", "residual_loss_w",
                                                       "residual_per_fet_part_w")}
            pred["loss_matched"]["total_loss_w"] = lm["result"]["pred_total_loss_w"]
            pred["loss_matched"]["note"] = ("diagnostic: unexplained loss (measured - modelled) added to the "
                                            "FETs; shows how much of the miss is loss vs heat transfer")
    return pred


def run_system(boards: list[str] | None = None, fast: bool = False, progress=None) -> dict:
    """All boards and points. ``fast`` = one point per board, no loss_matched diagnostic."""
    out: dict[str, Any] = {"schema": "boardsim.system_results/1",
                           "tolerance_rise_frac": TOLERANCE_RISE_FRAC,
                           "tolerance_loss_frac": TOLERANCE_LOSS_FRAC,
                           "fast": fast, "boards": {}}
    for bid in boards or ORDER:
        if not available(bid):
            out["boards"][bid] = {"status": "not fetched",
                                  "reason": "TI design files absent (gitignored; "
                                            "benchmarks/system/tools/fetch_and_convert.sh)"}
            continue
        pts = list_points(bid)
        if fast:
            pts = pts[:1]
        rows = []
        for pt in pts:
            if progress:
                progress(f"{bid} {pt['id']}")
            try:
                rows.append(run_point(bid, pt) if fast else run_point_both(bid, pt))
            except Exception as e:      # a failure is a recorded result, not a crash
                rows.append({"board": bid, "point": pt["id"], "error": f"{type(e).__name__}: {e}"})
        out["boards"][bid] = {"status": "run", "points": rows}
    return out


def write_results(results: dict, path: str | Path | None = None) -> Path:
    p = Path(path) if path else HERE / "results.json"
    p.write_text(json.dumps(results, indent=1))
    return p


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--fast", action="store_true", help="one point per board, no diagnostic")
    ap.add_argument("--out", default=None)
    ap.add_argument("--boards", nargs="*")
    a = ap.parse_args(argv)
    res = run_system(a.boards, a.fast, progress=lambda s: print("running", s, flush=True))
    p = write_results(res, a.out)
    for bid, b in res["boards"].items():
        if b["status"] != "run":
            print(f"{bid}: {b['status']}")
            continue
        for r in b["points"]:
            if "error" in r:
                print(f"{bid} {r['point']}: ERROR {r['error']}")
                continue
            print(f"{bid:12s} {r['point']:28s} pred {r['predicted_fet_c']} C vs meas {r['measured_fet_c']} C "
                  f"(rise err {r['rise_error_frac']:+.0%}) loss pred {r['result']['pred_total_loss_w']} W "
                  f"meas {r.get('measured_loss', {}).get('loss_w')}")
    print("wrote", p)
    return 0


if __name__ == "__main__":
    sys.exit(main())
