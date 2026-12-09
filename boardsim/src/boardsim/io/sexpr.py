"""Minimal, robust S-expression parser for KiCad files (.kicad_pcb, .kicad_sch, ...).

Parsed form: every list becomes a Python ``list``; every atom becomes a ``str``.
Quoted atoms become :class:`QStr` (a ``str`` subclass) so callers can tell ``(net 1)``
(net number) from ``(net "1")`` (net *name*, KiCad 10 style) when it matters.

Helpers ``find``/``find_all``/``value``/``num`` make walking the tree terse:

    pcb = parse(text)[0]              # the (kicad_pcb ...) node
    for fp in find_all(pcb, "footprint"):
        x, y = num(find(fp, "at"), 1), num(find(fp, "at"), 2)
"""
from __future__ import annotations

import gzip
import re
from pathlib import Path
from typing import Any, Iterator

Node = list  # (head, *args) -- head is node[0]


class QStr(str):
    """An atom that was double-quoted in the source."""
    __slots__ = ()


# one token: "(", ")", a quoted string (with backslash escapes), or a bare atom
_TOKEN = re.compile(r'\(|\)|"((?:[^"\\]|\\.)*)"|[^\s()"]+', re.S)
_ESC = re.compile(r'\\(.)', re.S)
_ESC_MAP = {"n": "\n", "t": "\t", "r": "\r"}


class SExprError(ValueError):
    pass


def parse(text: str) -> list[Any]:
    """Parse text into a list of top-level expressions (usually exactly one)."""
    root: list[Any] = []
    stack: list[list[Any]] = [root]
    for m in _TOKEN.finditer(text):
        tok = m.group(0)
        if tok == "(":
            new: list[Any] = []
            stack[-1].append(new)
            stack.append(new)
        elif tok == ")":
            if len(stack) == 1:
                raise SExprError(f"unbalanced ')' at offset {m.start()}")
            stack.pop()
        elif tok[0] == '"':
            body = m.group(1)
            if "\\" in body:
                body = _ESC.sub(lambda e: _ESC_MAP.get(e.group(1), e.group(1)), body)
            stack[-1].append(QStr(body))
        else:
            stack[-1].append(tok)
    if len(stack) != 1:
        raise SExprError(f"unbalanced '(' ({len(stack) - 1} unclosed)")
    return root


def read_text(path: str | Path) -> str:
    """Read a (possibly gzip-compressed, *.gz) text file as UTF-8."""
    p = Path(path)
    if p.suffix == ".gz":
        with gzip.open(p, "rt", encoding="utf-8") as f:
            return f.read()
    return p.read_text(encoding="utf-8")


def parse_file(path: str | Path) -> Node:
    """Parse a KiCad file and return its single top-level node."""
    exprs = parse(read_text(path))
    if not exprs or not isinstance(exprs[0], list):
        raise SExprError(f"{path}: no top-level s-expression")
    return exprs[0]


# ------------------------------------------------------------------ tree helpers

def head(node: Any) -> str | None:
    return node[0] if isinstance(node, list) and node and isinstance(node[0], str) else None


def find_all(node: Node, name: str) -> Iterator[Node]:
    """Direct children of `node` whose head is `name`."""
    for c in node[1:]:
        if isinstance(c, list) and c and c[0] == name:
            yield c


def find(node: Node, name: str) -> Node | None:
    """First direct child with head `name`, or None."""
    return next(find_all(node, name), None)


def walk(node: Node, name: str) -> Iterator[Node]:
    """All descendants (depth-first) with head `name` (does not descend into matches)."""
    for c in node[1:]:
        if isinstance(c, list) and c:
            if c[0] == name:
                yield c
            else:
                yield from walk(c, name)


def value(node: Node | None, name: str | None = None, default: Any = None, idx: int = 1) -> Any:
    """Atom `idx` of child `name` (or of `node` itself when name is None)."""
    if node is None:
        return default
    n = find(node, name) if name else node
    if n is None or len(n) <= idx or isinstance(n[idx], list):
        return default
    return n[idx]


def num(node: Node | None, idx: int = 1, default: float | None = None) -> float | None:
    """Float of atom `idx` of `node`; default if absent or non-numeric."""
    if node is None or len(node) <= idx or isinstance(node[idx], list):
        return default
    try:
        return float(node[idx])
    except ValueError:
        return default


def atoms(node: Node | None) -> list[str]:
    """All atom (non-list) arguments of `node` (excluding the head)."""
    return [] if node is None else [a for a in node[1:] if not isinstance(a, list)]
