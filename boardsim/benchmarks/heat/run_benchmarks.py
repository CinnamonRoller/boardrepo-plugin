"""Regenerate benchmarks/heat/jedec/results.json and print the table (python benchmarks/heat/run_benchmarks.py)."""
import json
from pathlib import Path

from boardsim.sims import heat
from boardsim.sims import heat_jedec as J

out = []
for d in J.DATASHEET_PARTS:
    b, l = J.jedec_board(d.package, "high", theta_jb=d.theta_jb, theta_jc=d.theta_jc_top, power_w=0.5)
    th = heat.run(b, l, {"cell_mm": 0.5}).data["components"]["U1"]["theta_ja_effective_c_w"]
    bl, _ = J.jedec_board(d.package, "low", theta_jb=d.theta_jb, theta_jc=d.theta_jc_top, power_w=0.5)
    tl = heat.run(bl, l, {"cell_mm": 0.5}).data["components"]["U1"]["theta_ja_effective_c_w"]
    out.append({"part": d.part, "package": d.package, "source": d.source, "datasheet_theta_ja": d.theta_ja,
                "theta_jc_top": d.theta_jc_top, "theta_jb": d.theta_jb,
                "predicted_high_k": round(th, 1), "error_high_k": round(th / d.theta_ja - 1, 3),
                "predicted_low_k": round(tl, 1)})
    print(f"{d.part:18s} {d.package:9s} ds {d.theta_ja:6.1f}  high-K {th:6.1f} ({th/d.theta_ja-1:+.1%})  low-K {tl:6.1f}")
Path(__file__).with_name("jedec").joinpath("results.json").write_text(json.dumps(out, indent=1))
