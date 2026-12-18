"""MCP, network discovery, PyJobKit, audit, and export. --stub only replaces Ollama."""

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
from test_model import fake_ollama

FIXTURE = [
    {"gaps": [{"focus": "Тюремная лирика Пушкина", "probe": "Узник Пушкин"}]},
    {
        "gap_id": 1,
        "reason": "Пока нет лирики Пушкина",
        "searches": [{"source": "wikisource", "query": "Узник (Пушкин)"}],
    },
    {"ids": [1]},
]


async def run(stub):
    with (
        tempfile.TemporaryDirectory() as td,
        fake_ollama(FIXTURE.copy()) if stub else nullcontext(),
    ):
        config = json.loads((ROOT / "sources.json").read_text(encoding="utf-8"))
        registry = Path(td) / "registry.json"
        registry.write_text(
            json.dumps({"wikisource": config["wikisource"]}), encoding="utf-8"
        )
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "slovnica", "mcp"],
            cwd=ROOT,
            env={
                **os.environ,
                "SLOVNICA_HOME": td,
                "SLOVNICA_OBJECTS": "",
                "SLOVNICA_SOURCES": str(registry),
                "SLOVNICA_AUTO_GOAL": "Выбери стихотворение из цикла русской лирики на тему свободы. Для проверки начни с названия «Узник (Пушкин)». Ищи именно по этому заголовку.",
                "SLOVNICA_AUTO_AUTHOR": "Пушкин",
                "SLOVNICA_AUTO_LIMIT": "1",
                "SLOVNICA_AUTO_INTERVAL": "1800",
            },
        )
        async with stdio_client(params) as (r, w), ClientSession(r, w) as client:
            await client.initialize()

            async def call(name):
                result = await client.call_tool(name, {})
                assert not result.isError, str(result)
                return result.structuredContent

            assert not (await call("auto_status"))["history"]
            report = await call("auto_step")
            print(json.dumps(report, ensure_ascii=False), flush=True)
            assert (
                report["status"] == "collected" and report["outcome"]["new_ready"] == 1
            ), report
            assert report["picks"][0]["title"] == "Узник (Пушкин)", report
            assert report["gaps"][0]["local"]["ready"] == 0
            assert (await call("auto_step"))["status"] == "waiting"
            history = await call("auto_status")
            assert history["last_24h"] == {"selected": 1, "rounds": 1}
            assert history["history"][0]["outcome"]["new_ready"] == 1
            assert (await call("stats"))["queue"]["jobs"] == {"success": 1}
            store = Store(td)
            assert store.audit()["ok"]
            assert store.export(Path(td) / "out")["count"] == 1
            print("Autonomous MCP OK. Model stub:", stub)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--stub", action="store_true")
    asyncio.run(run(parser.parse_args().stub))
