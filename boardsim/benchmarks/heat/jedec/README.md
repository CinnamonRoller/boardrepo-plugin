# JEDEC boards

Geometry in `src/boardsim/sims/heat_jedec.py` (board 114.3 x 76.2 x 1.6 mm, 2 oz traces 25 mm, 1 oz planes
~0.5 mm below each face, planes 74.2 x 74.2 mm centred, not connected to the package). Sources:
* TI SZZA017A / SPRA953C "IC Package Thermal Metrics" and "Using New Thermal Metrics" (JEDEC board construction).
* JEDEC JESD51-2A (still-air environment), JESD51-3 (low-K), JESD51-7 (high-K).
* Datasheets: see ../README.md table (TI document numbers and revisions; values read from the PDFs).
Package footprints are IPC-7351 nominal pads; they set the pad area through which the heat enters.
Not modelled: the JEDEC test enclosure (1 ft^3 cube) is replaced by open-air plate correlations.
