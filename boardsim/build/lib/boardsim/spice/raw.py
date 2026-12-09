"""SPICE raw-file parser (ngspice / Berkeley SPICE3 format), ASCII and binary, into numpy.

A raw file holds one or more *plots* (one per analysis). Each plot has a header
(Title, Date, Plotname, Flags, No. Variables, No. Points, Variables:) followed by
either ``Values:`` (ASCII) or ``Binary:`` (little-endian float64; complex plots store
(re, im) pairs for every variable).  ngspice writes plots of a run in an order of its
own choosing; use :meth:`RawFile.plot` to look one up by name.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np


@dataclass
class RawPlot:
    title: str
    plotname: str
    flags: str
    names: list[str]                       # lower-cased vector names, e.g. "v(out)", "i(v1)"
    types: list[str]                       # "voltage", "current", "time", ...
    data: dict[str, np.ndarray] = field(default_factory=dict)

    @property
    def complex(self) -> bool:
        return "complex" in self.flags

    @property
    def scale(self) -> np.ndarray:
        """The independent variable (time / frequency / sweep), first vector."""
        return self.data[self.names[0]]

    @property
    def scale_name(self) -> str:
        return self.names[0]

    def __getitem__(self, name: str) -> np.ndarray:
        return self.data[name.lower()]

    def get(self, name: str, default=None):
        return self.data.get(name.lower(), default)

    def __contains__(self, name: str) -> bool:
        return name.lower() in self.data

    def __len__(self) -> int:
        return len(self.scale) if self.names else 0


@dataclass
class RawFile:
    plots: list[RawPlot]

    def plot(self, kind: str) -> RawPlot | None:
        """First plot whose Plotname contains `kind` (case-insensitive), e.g. "transient"."""
        k = kind.lower()
        for p in self.plots:
            if k in p.plotname.lower():
                return p
        return None


def _parse_header(lines: list[str]) -> dict:
    hdr: dict = {"names": [], "types": []}
    in_vars = False
    for line in lines:
        if in_vars:
            parts = line.split()
            if len(parts) >= 3 and parts[0].isdigit():
                hdr["names"].append(parts[1].lower())
                hdr["types"].append(parts[2].lower())
                continue
            in_vars = False
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        key = key.strip().lower()
        val = val.strip()
        if key == "variables":
            in_vars = True
        elif key in ("title", "plotname", "flags", "date"):
            hdr[key] = val
        elif key == "no. variables":
            hdr["nvars"] = int(val)
        elif key == "no. points":
            hdr["npoints"] = int(val)
    return hdr


def parse_raw(blob: bytes) -> RawFile:
    """Parse the bytes of a raw file (any mix of ASCII and binary plots)."""
    plots: list[RawPlot] = []
    pos = 0
    n = len(blob)
    while pos < n:
        # read header lines until "Binary:" or "Values:"
        header_lines: list[str] = []
        mode = None
        while pos < n:
            end = blob.find(b"\n", pos)
            if end < 0:
                end = n
            line = blob[pos:end].decode("latin-1").rstrip("\r")
            pos = end + 1
            s = line.strip()
            if s.lower().startswith("binary:"):
                mode = "binary"
                break
            if s.lower().startswith("values:"):
                mode = "ascii"
                break
            if s:
                header_lines.append(line)
        if mode is None:
            break
        hdr = _parse_header(header_lines)
        nv = hdr.get("nvars", len(hdr["names"]))
        npts = hdr.get("npoints", 0)
        flags = hdr.get("flags", "real").lower()
        is_complex = "complex" in flags
        names = hdr["names"][:nv]
        if mode == "binary":
            width = 2 if is_complex else 1
            count = nv * npts * width
            arr = np.frombuffer(blob, dtype="<f8", count=count, offset=pos).copy()
            pos += count * 8
            if is_complex:
                arr = arr.reshape(npts, nv, 2)
                mat = arr[:, :, 0] + 1j * arr[:, :, 1]
            else:
                mat = arr.reshape(npts, nv)
        else:
            mat = np.zeros((npts, nv), dtype=complex if is_complex else float)
            # tokens: "<idx> <val0>\n <val1>\n ..." ; complex values "re,im"
            got = 0
            tokens: list[str] = []
            while got < npts and pos < n:
                end = blob.find(b"\n", pos)
                if end < 0:
                    end = n
                line = blob[pos:end].decode("latin-1").strip()
                pos = end + 1
                if not line:
                    continue
                if not tokens and line.lower().startswith(("title:", "plotname:")):
                    pos -= len(line) + 1
                    break
                tokens.extend(line.split())
                # first token of a point is the index
                while len(tokens) >= nv + 1:
                    vals = tokens[1:nv + 1]
                    tokens = tokens[nv + 1:]
                    for j, v in enumerate(vals):
                        if is_complex:
                            re, _, im = v.partition(",")
                            mat[got, j] = complex(float(re), float(im or 0.0))
                        else:
                            mat[got, j] = float(v)
                    got += 1
            mat = mat[:got]
        data = {}
        for j, name in enumerate(names):
            col = mat[:, j]
            # the scale (time/sweep) is stored as complex with zero imag in complex plots
            if is_complex and j == 0:
                col = col.real
            data[name] = np.ascontiguousarray(col)
        plots.append(RawPlot(
            title=hdr.get("title", ""), plotname=hdr.get("plotname", ""), flags=flags,
            names=names, types=hdr["types"][:nv], data=data,
        ))
        # skip separator whitespace
        while pos < n and blob[pos:pos + 1] in (b"\n", b"\r", b" ", b"\t"):
            pos += 1
    return RawFile(plots)


def read_raw(path: str) -> RawFile:
    with open(path, "rb") as f:
        return parse_raw(f.read())
