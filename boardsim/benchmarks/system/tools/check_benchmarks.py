"""Sanity-check benchmarks/system: every benchmark.json parses, cites a page for
every measurement, and its design/*.kicad_pcb.gz loads with boardsim's importer.

    PYTHONPATH=src python3 benchmarks/system/tools/check_benchmarks.py
"""
import gzip
import json
import pathlib
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent.parent


def main() -> int:
    from boardsim.io.kicad import load_pcb

    bad = 0
    for bj in sorted(HERE.glob("*/benchmark.json")):
        d = json.loads(bj.read_text())
        for m in d["measurements"]:
            if "page" not in m.get("source", {}):
                print(f"{bj.parent.name}: measurement {m['id']} has no source page"); bad += 1
        gz = bj.parent / d["design_files"]["file"]
        with tempfile.TemporaryDirectory() as td:
            pcb = pathlib.Path(td) / gz.name[:-3]
            pcb.write_bytes(gzip.decompress(gz.read_bytes()))
            board = load_pcb(str(pcb))
        print(f"{d['id']}: rank {d['rank']}, {len(d['measurements'])} measurements, "
              f"{len(board.components)} components, {len(board.zones)} zones, {len(board.vias)} vias")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
