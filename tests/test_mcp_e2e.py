"""End-to-end MCP stdio client/server test for cad-audit-mcp."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tests.fixtures import build_broken_plan, build_clean_plan


def _parse(res) -> dict:
    return json.loads(res.content[0].text)


async def _run_e2e(tmp_path: Path) -> None:
    clean = build_clean_plan(tmp_path / "clean_plan.dxf")
    broken = build_broken_plan(tmp_path / "broken_plan.dxf")
    env = dict(os.environ)
    env["CAD_AUDIT_ALLOWED_DIRS"] = str(tmp_path)
    env["CAD_AUDIT_TOOLSET"] = "legacy"
    params = StdioServerParameters(command=sys.executable, args=["-m", "cad_audit_mcp.server"], env=env)
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            tools = {t.name for t in (await session.list_tools()).tools}
            assert tools == {"cad_inspect", "cad_extract_bom", "cad_audit", "cad_render_preview", "cad_check_credits",
                       "dxf_auto_fix", "dxf_to_boq_xlsx", "dxf_qa_report_html"}

            ins = _parse(await session.call_tool("cad_inspect", {"file_path": str(clean)}))
            assert ins["ok"] is True and ins["units"]["name"] == "m"

            bom = _parse(await session.call_tool("cad_extract_bom", {"file_path": str(clean), "unit": "m"}))
            assert bom["ok"] is True
            wall = next(g for g in bom["groups"] if g["group"] == "WALL")
            assert abs(wall["area"] - 50.0) < 1e-6

            ok = _parse(await session.call_tool("cad_audit", {"file_path": str(clean), "output_dir": str(tmp_path / "o1")}))
            assert ok["ok"] is True and ok["gate_passed"] is True

            bad = _parse(await session.call_tool("cad_audit", {"file_path": str(broken), "output_dir": str(tmp_path / "o2")}))
            assert bad["ok"] is True and bad["gate_passed"] is False
            assert len(bad["defect_crops"]) >= 5

            prev = _parse(await session.call_tool("cad_render_preview", {"file_path": str(clean), "output_path": str(tmp_path / "p.png")}))
            assert prev["ok"] is True and Path(prev["path"]).is_file()

            cr = _parse(await session.call_tool("cad_check_credits", {}))
            assert cr["ok"] is True

            blocked = _parse(await session.call_tool("cad_inspect", {"file_path": "https://example.com/a.dxf"}))
            assert blocked["ok"] is False


def test_mcp_stdio_e2e(tmp_path: Path) -> None:
    asyncio.run(_run_e2e(tmp_path))
