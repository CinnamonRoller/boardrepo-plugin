"""Tests for the boardsim command line."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from boardsim import cli
from boardsim.model import board_from_json, load_case_from_json

ROOT = Path(__file__).resolve().parents[1]
POWER = ROOT / "benchmarks" / "power"
ECC = ROOT / "benchmarks" / "boards" / "ecc83_kicad7" / "ecc83-pp.kicad_pcb"
PIC = ROOT / "benchmarks" / "boards" / "pic_programmer_kicad6" / "pic_programmer.kicad_pcb.gz"
needs_ngspice = pytest.mark.skipif(shutil.which("ngspice") is None, reason="ngspice missing")


def test_parse_options():
    assert cli.parse_options(["max_iter=5", "heat.cell_mm=1.5", "x=abc", "t=true"]) == {
        "max_iter": 5, "heat": {"cell_mm": 1.5}, "x": "abc", "t": True}
    with pytest.raises(ValueError):
        cli.parse_options(["novalue"])


@needs_ngspice
def test_run_prints_table_and_writes_json(tmp_path, capsys):
    out = tmp_path / "r.json"
    rc = cli.main(["run", str(POWER / "example_board.json"), str(POWER / "example_load.json"),
                   "--sims", "power,circuit", "--out", str(out)])
    text = capsys.readouterr().out
    assert rc == 0
    assert "power" in text and "circuit" in text and "overall" in text
    assert "Largest losses" in text
    data = json.loads(out.read_text())
    assert set(data["results"]) == {"power", "circuit", "overall"}
    assert data["results"]["power"]["sim"] == "power"
    assert data["results"]["overall"]["data"]["converged"] is True


def test_run_unknown_sim_and_missing_file(capsys):
    assert cli.main(["run", str(POWER / "example_board.json"), str(POWER / "example_load.json"),
                     "--sims", "warp"]) == 2
    assert "unknown simulation" in capsys.readouterr().err
    assert cli.main(["run", "/no/such.json", str(POWER / "example_load.json")]) == 2
    assert "not found" in capsys.readouterr().err


def test_run_exit_code_one_on_failed_sim(tmp_path, monkeypatch, capsys):
    from boardsim.sims import power

    def boom(*a, **k):
        raise RuntimeError("nope")
    monkeypatch.setattr(power, "run", boom)
    rc = cli.main(["run", str(POWER / "example_board.json"), str(POWER / "example_load.json"),
                   "--sims", "power"])
    out = capsys.readouterr().out
    assert rc == 1 and "FAIL" in out and "nope" in out


def test_import_roundtrip(tmp_path, capsys):
    out = tmp_path / "board.json"
    assert cli.main(["import", str(ECC), "--out", str(out)]) == 0
    assert "components" in capsys.readouterr().out
    b = board_from_json(out.read_text())
    assert b.components and b.tracks and b.copper_layers()
    # the converted JSON is accepted by `run` and equals the direct import
    assert len(cli.load_board(out).components) == len(cli.load_board(ECC).components)


def test_example_load_for_kicad_board(capsys):
    assert cli.main(["example-load", str(PIC)]) == 0
    lc = load_case_from_json(capsys.readouterr().out)
    assert lc.supplies and lc.supplies[0].at and lc.supplies[0].voltage_v > 0
    board = cli.load_board(PIC)
    refs = {c.ref for c in board.components}
    assert lc.supplies[0].at.split(".")[0] in refs
    assert lc.supplies[0].net in board.nets


def test_example_load_parses_voltage_from_name():
    assert cli._volts_from_name("+12V_IN") == 12.0
    assert cli._volts_from_name("+3V3") == 3.3
    assert cli._volts_from_name("VBUS") is None


@pytest.mark.slow
@needs_ngspice
def test_template_load_runs_on_real_board(tmp_path, capsys):
    """example-load output is a valid input for `run` on a real board."""
    lc = tmp_path / "load.json"
    cli.main(["example-load", str(PIC)])
    lc.write_text(capsys.readouterr().out)
    rc = cli.main(["run", str(PIC), str(lc), "--sims", "power,circuit,heat,copper",
                   "--out", str(tmp_path / "o.json")])
    assert rc in (0, 1)
    assert (tmp_path / "o.json").exists()
