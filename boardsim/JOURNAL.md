# boardsim journal

Decisions, discoveries, limitations and things to look at. Newest entries at the top of each
section. "**Look at**" marks items that need your judgement.

## Decisions

- **Where the code lives.** You asked for a separate repo; I can't create GitHub repositories
  from the cloud session, so it lives on branch `board-sim` of your fork
  `CinnamonRoller/boardrepo-plugin`, in its own `boardsim/` folder. `main` is untouched, so the
  plugin can still go upstream cleanly. Moving `boardsim/` into its own repo later is a
  `git subtree split` away. **Look at:** whether you want a real separate repo.
- **Python** for everything: numpy/scipy for our own solvers, subprocess wrappers for ngspice
  and Renode. Ports well to Modal (Python-native).
- **Our own solvers for copper and heat** rather than Elmer/OpenFOAM: a PCB is a thin layered
  plate, so a 2.5D finite-volume model (one grid per layer, coupled through the dielectric)
  is accurate and orders of magnitude faster than general 3D FEM. Elmer remains a possible
  cross-check.
- **No full CFD.** Convection uses published correlations (natural/forced convection from a
  plate), as VISION.md says.
- **Geometry in mm, everything else SI** (see `model.py` header) to match KiCad files.

## Discoveries

- Renode has no STM32G4 model (it has STM32G0, F4, F412, F429, nRF52840 among others). Cuprio's
  demo runs on an emulated STM32G474, so they wrote their own model or used something else.

## Limitations / open issues

(filled in as modules land)

## Progress log

- Set up branch, VISION.md, DESIGN.md (module contract), shared data model, pyproject.
