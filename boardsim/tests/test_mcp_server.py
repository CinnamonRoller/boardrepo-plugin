"""MCP server: tools are listed and callable through the SDK's in-process client."""
from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import pytest

pytest.importorskip("mcp")
from boardsim import mcp_server  # noqa: E402

POWER = Path(__file__).resolve().parents[1] / "benchmarks" / "power"
TOOLS = {"import_board", "simulate", "simulate_one", "list_simulations", "explain_result"}


def _payload(result) -> dict:
    sc = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
    if isinstance(sc, dict) and sc:
        return sc.get("result", sc) if list(sc) == ["result"] else sc
    return json.loads(result.content[0].text)


async def _with_client(fn):
    try:
        from mcp import Client                           # mcp 2.x
    except ImportError:                                  # mcp 1.x
        from mcp.shared.memory import create_connected_server_and_client_session as connect
        async with connect(mcp_server.mcp._mcp_server) as session:
            return await fn(session)
    async with Client(mcp_server.mcp) as client:
        return await fn(client)


def test_lists_tools_with_honest_descriptions():
    async def go(c):
        return (await c.list_tools()).tools
    tools = asyncio.run(_with_client(go))
    assert {t.name for t in tools} == TOOLS
    sim = next(t for t in tools if t.name == "simulate")
    assert "uncertainty" in sim.description.lower() and "assumptions" in sim.description.lower()


def test_list_simulations_and_explain():
    async def go(c):
        a = await c.call_tool("list_simulations", {})
        b = await c.call_tool("explain_result", {"sim": "heat"})
        return _payload(a), _payload(b)
    sims, heat = asyncio.run(_with_client(go))
    assert set(sims["simulations"]) == {"power", "circuit", "heat", "copper", "firmware", "case"}
    assert "LOW" in heat["accuracy"] or "low" in heat["accuracy"]


@pytest.mark.skipif(shutil.which("ngspice") is None, reason="ngspice missing")
def test_import_and_simulate():
    board = str(POWER / "example_board.json")
    load = (POWER / "example_load.json").read_text()

    async def go(c):
        imp = _payload(await c.call_tool("import_board", {"path": board}))
        sim = _payload(await c.call_tool("simulate", {"board_path": board,
                                                      "load_case_json": load,
                                                      "sims": ["power", "circuit"]}))
        one = _payload(await c.call_tool("simulate_one", {"sim": "power", "board_path": board,
                                                          "load_case_json": load}))
        exp = _payload(await c.call_tool("explain_result", {"sim": "power",
                                                            "section": "totals"}))
        bad = _payload(await c.call_tool("simulate_one", {"sim": "nope", "board_path": board,
                                                          "load_case_json": load}))
        return imp, sim, one, exp, bad
    imp, sim, one, exp, bad = asyncio.run(_with_client(go))
    assert imp["board"]["components"] == 13 and imp["template_load_case"]["supplies"]
    assert sim["overall"]["ok"] and set(sim["simulations"]) == {"power", "circuit"}
    p = sim["simulations"]["power"]
    assert p["uncertainty"] and p["assumptions"] and "top_dissipators_w" in p["key_numbers"]
    assert len(json.dumps(sim)) < 40000                  # summaries, not giant maps
    assert one["sim"] == "power" and one["ok"]
    assert exp["last_run"]["board"] and "totals" in exp["section"]
    assert "error" in bad
