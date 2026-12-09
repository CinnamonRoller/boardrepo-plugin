"""End-to-end MEASURED benchmarks on the TI reference-design boards (tier 3).

The converted TI layouts are NOT in git (TI licence; gitignored under benchmarks/system/*/design/).
These tests skip cleanly when they are absent; ``benchmarks/system/tools/fetch_and_convert.sh``
regenerates them. They assert that the whole pipeline (KiCad load with the recorded stack-up ->
Power <-> Heat iteration -> Copper -> comparison with the measurement) runs, converges and records
its errors, and that the temperature-rise error stays inside the *documented, loose* tolerance
below. They do not claim the prediction is accurate: see ``benchmarks/RESULTS.md`` for the honest
numbers and the reasons for each miss (undocumented ambient and loss split, Heat's known -14 % bias).

Two kinds of threshold, both documented:
  * the *target* (RS.TOLERANCE_RISE_FRAC = RS.TOLERANCE_LOSS_FRAC = 30 %) is what benchmarks/RESULTS.md
    scores pass/fail against; several points miss it (reasons in RESULTS.md).
  * the *regression bounds* below (TOLERANCE_BY_BOARD, LOSS_BOUND) are what these tests assert. They are
    set from the recorded results (benchmarks/system/results.json) with headroom, so the suite catches a
    pipeline that gets worse or breaks, without pretending the model is within 30 % everywhere.
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "benchmarks" / "system"))
import run_system as RS  # noqa: E402

# Regression bounds on |predicted rise / measured rise - 1|. Recorded worst cases: 010056 -16 %,
# 01485 -38 %, 010956 -60 % (no loss data, assumed theta_JB, no copper), 00774 -34 %.
TOLERANCE_BY_BOARD = {"tida-010056": 0.30, "tida-01485": 0.45, "tida-010956": 0.70, "tida-00774": 0.45}
# Total-loss error bound: the models explain only about half of the measured whole-board loss
# (recorded -40 % .. -59 %): FET conduction + shunt + driver + copper; cap/cable/commutation loss is missing.
LOSS_BOUND = 0.65

# ---------------------------------------------------------------- pure helpers (need no TI files)

def test_loss_table_interpolation():
    rows = [[10.0, 2.0], [20.0, 6.0]]
    v, ex = RS._interp(rows, 15.0, 0, 1)
    assert v == pytest.approx(4.0) and not ex
    v, ex = RS._interp(rows, 25.0, 0, 1)
    assert v == pytest.approx(8.0) and ex


def test_documented_tolerances_and_configs_consistent():
    assert set(RS.ORDER) == set(RS.CONFIGS) == set(TOLERANCE_BY_BOARD)
    assert 0 < RS.TOLERANCE_RISE_FRAC <= 0.5
    for cfg in RS.CONFIGS.values():
        assert cfg["fet"]["rds25"] > 0 and cfg["fet"]["hot"][0] > 1.0


def test_extra_loss_zero_at_full_duty_and_positive_below():
    cfg = RS.CONFIGS["tida-010056"]
    pt = dict(vin=54.0, idc=30.0, i_rms=26.6, duty=1.0, pwm_khz=20.0)
    assert RS._extra_loss(cfg, pt, True)[0] == 0.0 and RS._extra_loss(cfg, pt, False)[0] == 0.0
    pt["duty"] = 0.95
    assert RS._extra_loss(cfg, pt, True)[0] > 0.0      # switching + Qrr on the PWM'd high side
    assert RS._extra_loss(cfg, pt, False)[0] > 0.0     # body-diode freewheeling on the low side


def test_absent_design_files_report_not_fetched(monkeypatch, tmp_path):
    monkeypatch.setattr(RS, "board_dir", lambda b: tmp_path / b)
    assert not RS.available("tida-010056")
    res = RS.run_system(["tida-010056"])
    assert res["boards"]["tida-010056"]["status"] == "not fetched"
    with pytest.raises(FileNotFoundError):
        RS.load_board("tida-010056")


@pytest.mark.parametrize("bid", RS.ORDER)
def test_benchmark_json_points_parse(bid):
    pts = RS.list_points(bid)
    assert pts
    for p in pts:
        assert p["measured_fet_c"] > p["ambient_image_c"]
        assert p["ambient_c"] > 0
        assert (p["ambient_assumed"] and p["ambient_c"] == RS.DEFAULT_AMBIENT_C) or not p["ambient_assumed"]


# ---------------------------------------------------------------- with the TI layouts

@pytest.mark.parametrize("bid", RS.ORDER)
def test_board_loads_with_recorded_stackup(bid):
    if not RS.available(bid):
        pytest.skip(f"{bid}: TI design files not fetched (benchmarks/system/tools/fetch_and_convert.sh)")
    b = RS.load_board(bid)
    bj = RS.load_benchmark(bid)
    cu = [x["cu_um"] for x in bj["board"]["stackup"]["layers"] if "cu_um" in x]
    assert [round(l.thickness_mm * 1000) for l in b.copper_layers()] == cu
    for ref in RS.CONFIGS[bid]["fet_refs"]:
        assert b.component(ref)                       # the FETs named in the config exist
    if bj["board"]["stackup"].get("finished_thickness_mm"):
        assert b.thickness_mm() == pytest.approx(bj["board"]["stackup"]["finished_thickness_mm"], abs=0.02)


def _check_row(row, bid):
    assert "error" not in row, row
    r = row["result"]
    assert r["ok"], r
    assert r["converged"], "Power<->Heat iteration did not converge"
    assert not r["sims_failed"], r["sims_failed"]
    assert r["pred_fet_tj_max_c"] is not None and math.isfinite(r["pred_fet_tj_max_c"])
    assert r["pred_fet_tj_max_c"] > row["ambient_used_c"]
    assert r["pred_fet_loss_w"] > 0 and r["pred_total_loss_w"] >= r["pred_fet_loss_w"]
    # errors are recorded, not just asserted
    assert row["rise_error_frac"] is not None and row["temp_error_c"] is not None
    assert row["assumptions"]
    tol = TOLERANCE_BY_BOARD[bid]
    assert abs(row["rise_error_frac"]) <= tol, (
        f"{bid}/{row['point']}: predicted rise {row['predicted_rise_c']} K vs measured {row['measured_rise_c']} K "
        f"({row['rise_error_frac']:+.0%}) outside the documented regression bound +/-{tol:.0%}")


@pytest.mark.parametrize("bid", RS.ORDER)
def test_pipeline_first_point(bid):
    """One operating point per board: runs, converges, records predicted-vs-measured."""
    if not RS.available(bid):
        pytest.skip(f"{bid}: TI design files not fetched (benchmarks/system/tools/fetch_and_convert.sh)")
    pt = RS.list_points(bid)[0]
    row = RS.run_point(bid, pt)
    _check_row(row, bid)
    assert row["ambient_used_c"] == (pt["ambient_c"])
    if "measured_loss" in row:
        assert abs(row["loss_error_frac"]) <= LOSS_BOUND


@pytest.mark.slow
@pytest.mark.parametrize("bid", RS.ORDER)
def test_all_points_and_loss_matched_diagnostic(bid):
    if not RS.available(bid):
        pytest.skip(f"{bid}: TI design files not fetched (benchmarks/system/tools/fetch_and_convert.sh)")
    for pt in RS.list_points(bid):
        row = RS.run_point_both(bid, pt)
        _check_row(row, bid)
        lm = row.get("loss_matched")
        if lm:
            # adding the unexplained loss can only make the board hotter
            assert lm["predicted_fet_c"] >= row["predicted_fet_c"] - 0.5


def test_recorded_results_file_is_valid_json_and_documents_errors():
    p = ROOT / "benchmarks" / "system" / "results.json"
    if not p.exists():
        pytest.skip("benchmarks/system/results.json not generated yet (python benchmarks/system/run_system.py)")
    res = json.loads(p.read_text())
    assert res["tolerance_rise_frac"] == RS.TOLERANCE_RISE_FRAC
    for bid, b in res["boards"].items():
        assert b["status"] in ("run", "not fetched")
        for pt in b.get("points", []):
            assert "error" in pt or ("rise_error_frac" in pt and pt["assumptions"])
