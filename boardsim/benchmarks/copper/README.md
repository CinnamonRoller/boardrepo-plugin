# Copper benchmarks

Data in `cases.json`, executed by `tests/test_copper.py` (`python -m pytest tests/test_copper.py`).
Perf board: `perf_board.py` (`python benchmarks/copper/perf_board.py 0.2`).

| case | tier | reference | achieved |
|---|---|---|---|
| straight trace (20 and 100 degC) | 1 | R = rho L/(w t); R(T) = R20 (1 + 0.00393 (T-20)) | exact (<1e-6) |
| diagonal 30 deg off-grid trace | 1 | same, trace not grid-aligned | +2.4 % at 0.1 mm, +1.2 % at 0.05 mm (first order) |
| via barrel | 1 | R = rho L/(pi (d+t) t) | exact (formula), run() record within 2 % |
| parallel traces | 1 | R1 R2/(R1+R2), current split by width | <1 % |
| L corner | 1 | 0.559 squares (Hastings, *The Art of Analog Layout*; conformal map) | +0.016 sq at 0.1 mm, +0.002 sq at 0.025 mm |
| radial disc | 1 | R = ln(r2/r1)/(2 pi sigma t) (Ramo/Whinnery/Van Duzer) | -0.6 % at 0.1 mm, -0.4 % at 0.05 mm |
| via array split | 1 | I_k = I G_k / sum G | <1e-9 |
| IPC-2221 | 3 | 1 A, 1 oz, 10 degC: 11.8 mil ext / 30.7 mil int (4pcb.com / Advanced Circuits calculator) | 11.83 / 30.76 mil |
| IPC-2152 fit | 3 | smps.us curve fit; 10 A, 20 degC -> 513.1 mil^2 (chart reading 500) | 513.09 mil^2 |

Sources: R = rho L/A (definition); Hastings 2006; Ramo, Whinnery, Van Duzer, *Fields and Waves in
Communication Electronics*; IPC-2221B s.6.2, IPC-2152 Fig. 5-2 (curve fit coefficients as
published on smps.us "Calculation of PCB trace width based on IPC-2152").
Performance: 100 x 100 mm, 4 layers, 0.2 mm cells, 2 nets (~0.9 M nodes): 3.5-4 s on one core.
