"""Run via MCP against Wikisource. Default uses the configured Ollama. --stub simulates it."""

import argparse
import asyncio
import json
import os
import sys
import tempfile
from contextlib import nullcontext
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from slovnica.store import Store
from test_model import fake_ollama, PLAN, PICK


async def run(stub):
    with (
        tempfile.TemporaryDirectory() as td,
        fake_ollama([{"ids": [2]}, PLAN, PICK, PLAN, PICK]) if stub else nullcontext(),
    ):
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "slovnica", "mcp"],
            cwd=ROOT,
            env={
                **os.environ,
                "SLOVNICA_HOME": td,
                "SLOVNICA_OBJECTS": "",
                "SLOVNICA_SOURCES": str(ROOT / "sources.json"),
            },
        )
        async with stdio_client(params) as (r, w), ClientSession(r, w) as client:
            await client.initialize()

            async def call(name, **kwargs):
                result = await client.call_tool(name, kwargs)
                assert not result.isError, str(result)
                return result.structuredContent

            check = await call("model_check")
            assert check["ok"]
            kwargs = {
                "task": "Скачай только стихотворение А. С. Пушкина «Узник». Для поиска используй название «Узник (Пушкин)».",
                "sources": ["wikisource"],
                "limit": 1,
            }
            first = await call("smart_collect", **kwargs)
            assert not first["errors"] and first["new_documents"] == 1, first
            hit = first["results"][0]
            assert hit["title"] == "Узник (Пушкин)" and hit["status"] == "done", hit
            second = await call("smart_collect", **kwargs)
            assert not second["errors"] and second["new_documents"] == 0, second
            assert second["results"][0]["job_id"] == hit["job_id"]
            stats = await call("stats")
            assert stats["queue"]["jobs"] == {"success": 1} and stats["origins"] == 1
            data = Store(td)
            assert data.audit()["ok"]
            assert data.export(Path(td) / "snapshot")["count"] == 1
            print(
                json.dumps(
                    {
                        "stub": stub,
                        "check": check,
                        "title": hit["title"],
                        "candidates": first["candidates"],
                        "queue": stats["queue"],
                        "documents": stats["documents"],
                        "export_count": 1,
                    },
                    ensure_ascii=False,
                )
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--stub", action="store_true")
    asyncio.run(run(parser.parse_args().stub))
