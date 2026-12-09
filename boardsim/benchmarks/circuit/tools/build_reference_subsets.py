"""Rebuild benchmarks/circuit/{ngspice42,xyce}/ from upstream checkouts and score them.

    git clone --depth 1 --branch ngspice-42 https://github.com/ngspice/ngspice   # or SourceForge
    git clone --depth 1 --filter=blob:none --sparse https://github.com/Xyce/Xyce_Regression
    (cd Xyce_Regression && git sparse-checkout set Netlists OutputData)
    python build_reference_subsets.py --ngspice ngspice --xyce Xyce_Regression

Selection rules (fixed before looking at results; see benchmarks/circuit/README.md):
  ngspice: every tests/**/NAME.cir having a NAME.out gold; stored if it has no .control block and
           the gold holds .print tables (excluded cases are only listed in the manifest).
  Xyce:    every OutputData/DIR/NAME.cir.prn with a Netlists/DIR/NAME.cir; the netlist must be
           translatable (reference.xyce_to_ngspice) and run in ngspice-42; ONE case per Xyce test
           directory (first alphabetically); .prn < 150 kB.
"""
import argparse
import glob
import json
import os
import shutil

from boardsim.spice.reference import run_ngspice_case, run_xyce_case

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def ngspice(src):
    root = os.path.join(src, "tests")
    dst = os.path.join(HERE, "ngspice42")
    shutil.rmtree(dst, ignore_errors=True)
    cases = []
    stored_dirs = set()
    for out in sorted(glob.glob(root + "/**/*.out", recursive=True)):
        cir = out[:-4] + ".cir"
        if not os.path.exists(cir):
            continue
        rel = os.path.relpath(cir, root)
        r = run_ngspice_case(cir, out, timeout=60)
        cases.append({"case": rel, "status": r.status, "max_error": r.max_error,
                      "tolerance": r.tolerance, "reason": r.reason,
                      "skipped_columns": r.skipped_columns})
        if r.status != "excluded" or "no comparable" in r.reason:
            stored_dirs.add(os.path.dirname(rel))
            for f in (cir, out):
                os.makedirs(os.path.dirname(os.path.join(dst, os.path.relpath(f, root))), exist_ok=True)
                shutil.copy(f, os.path.join(dst, os.path.relpath(f, root)))
    for d in stored_dirs:      # model / include files next to the netlists
        for f in os.listdir(os.path.join(root, d)):
            p = os.path.join(root, d, f)
            if (os.path.isfile(p) and f.endswith((".mod", ".h", ".lib", ".inc", ".model", ".sub"))
                    and os.path.getsize(p) < 300_000):
                os.makedirs(os.path.join(dst, d), exist_ok=True)
                shutil.copy(p, os.path.join(dst, d, f))
    shutil.copy(os.path.join(src, "COPYING"), os.path.join(dst, "COPYING.ngspice"))
    json.dump({"source": "ngspice tag ngspice-42 (tests/)", "cases": cases},
              open(os.path.join(dst, "manifest.json"), "w"), indent=1)


def xyce(src):
    dst = os.path.join(HERE, "xyce")
    shutil.rmtree(dst, ignore_errors=True)
    per_dir = {}
    allres = []
    for prn in sorted(glob.glob(src + "/OutputData/*/*.prn")):
        if os.path.getsize(prn) > 150_000:
            continue
        d = os.path.basename(os.path.dirname(prn))
        name = os.path.basename(prn)[:-4]
        cir = os.path.join(src, "Netlists", d, name)
        if not os.path.exists(cir):
            continue
        r = run_xyce_case(cir, prn, timeout=30)
        allres.append({"dir": d, "case": name, "status": r.status, "reason": r.reason[:100]})
        if r.status in ("pass", "fail") and d not in per_dir:
            per_dir[d] = (cir, prn, r)
    cases = []
    for d, (cir, prn, r) in sorted(per_dir.items()):
        os.makedirs(os.path.join(dst, d), exist_ok=True)
        shutil.copy(cir, os.path.join(dst, d))
        shutil.copy(prn, os.path.join(dst, d))
        cases.append({"case": f"{d}/{os.path.basename(cir)}", "status": r.status,
                      "max_error": r.max_error, "tolerance": r.tolerance,
                      "columns": len(r.columns), "skipped_columns": r.skipped_columns})
    from collections import Counter
    json.dump({"source": "Xyce_Regression master", "pool_counts": Counter(a["status"] for a in allres),
               "pool_exclusion_reasons": Counter(a["reason"] for a in allres if a["status"] != "pass"
                                                 and a["status"] != "fail").most_common(25),
               "cases": cases},
              open(os.path.join(dst, "manifest.json"), "w"), indent=1)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--ngspice", required=True)
    ap.add_argument("--xyce", required=True)
    a = ap.parse_args()
    ngspice(a.ngspice)
    xyce(a.xyce)
