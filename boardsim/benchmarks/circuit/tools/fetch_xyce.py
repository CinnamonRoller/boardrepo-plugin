"""Download the curated Xyce_Regression subset listed in ../xyce/manifest.json.

The Xyce regression files are GPLv3, so they are not committed to this MIT-licensed repo;
this script fetches exactly the files the benchmark uses, at a pinned commit, into
benchmarks/circuit/xyce/<DIR>/ (gitignored). Usage:

    python benchmarks/circuit/tools/fetch_xyce.py
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = "https://github.com/Xyce/Xyce_Regression"
COMMIT = "480cd7ace5a50ca242fcfa73a3ca3a54c008ff40"
HERE = Path(__file__).resolve().parent
DEST = HERE.parent / "xyce"


def main() -> int:
    cases = [c["case"] for c in json.loads((DEST / "manifest.json").read_text())["cases"]]
    dirs = sorted({c.split("/")[0] for c in cases})
    with tempfile.TemporaryDirectory() as tmp:
        clone = Path(tmp) / "xr"
        run = lambda *a, **k: subprocess.run(a, check=True, **k)  # noqa: E731
        run("git", "init", "-q", str(clone))
        run("git", "-C", str(clone), "remote", "add", "origin", REPO)
        run("git", "-C", str(clone), "config", "core.sparseCheckout", "true")
        sparse = [f"Netlists/{d}/" for d in dirs] + [f"OutputData/{d}/" for d in dirs]
        (clone / ".git" / "info" / "sparse-checkout").write_text("\n".join(sparse) + "\n")
        run("git", "-C", str(clone), "fetch", "-q", "--depth", "1", "--filter=blob:none",
            "origin", COMMIT)
        run("git", "-C", str(clone), "checkout", "-q", "FETCH_HEAD")
        missing = 0
        for case in cases:
            d, name = case.split("/", 1)
            for src, dst in ((clone / "Netlists" / d / name, DEST / case),
                             (clone / "OutputData" / d / f"{name}.prn", DEST / f"{case}.prn")):
                if not src.exists():
                    print(f"missing upstream: {src.relative_to(clone)}", file=sys.stderr)
                    missing += 1
                    continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dst)
    print(f"fetched {len(cases)} cases into {DEST} ({missing} files missing)")
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
