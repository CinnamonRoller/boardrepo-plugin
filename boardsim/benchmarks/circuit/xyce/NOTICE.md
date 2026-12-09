# Notice: Xyce_Regression test files

The `*.cir` and `*.cir.prn` files used here are NOT committed (they are GPLv3 and this repo is\nMIT). `../tools/fetch_xyce.py` downloads them, unmodified, from
https://github.com/Xyce/Xyce_Regression (commit 480cd7ace5a50ca242fcfa73a3ca3a54c008ff40,
`Netlists/<DIR>/` and `OutputData/<DIR>/`).

Copyright 2019 National Technology & Engineering Solutions of Sandia, LLC (NTESS).
Xyce and its regression suite are free software under the **GNU General Public License v3 or
later** (see https://www.gnu.org/licenses/gpl-3.0.html and the upstream `COPYING`).
They are included only as test data for comparing ngspice results with Xyce's published outputs.
They are not part of the installed `boardsim` package.  Do not relicense them.
