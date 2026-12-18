"""Run from project root. --live runs an additional real discovery + two text fetches."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import asyncio
import os
import json
import tempfile
import argparse
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from slovnica.store import Store
from slovnica.formats import digest


async def run(live):
    with tempfile.TemporaryDirectory() as td:
        s = Store(td)
        if not live:
            s.put(
                "Ручей бежит к озеру.",
                dict(
                    title="Ручей",
                    kind="story",
                    url="https://example.org/1",
                    source="test",
                ),
                digest("Ручей бежит к озеру.".encode()),
                "txt",
            )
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
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                tools = sorted(x.name for x in (await client.list_tools()).tools)
                assert len(tools) == 13 and {
                    "smart_collect",
                    "bundle_items",
                    "model_check",
                    "auto_status",
                    "auto_step",
                } <= set(tools), tools

                async def call(name, **args):
                    result = await client.call_tool(name, args)
                    assert not result.isError, str(result)
                    obj = result.structuredContent
                    if not obj:
                        return []
                    return obj.get("result", obj)

                assert len(await call("list_sources")) >= 2
                if live:
                    primary = (
                        await call("search_online", query="Узник (Пушкин)", limit=1)
                    )[0]
                    assert (
                        primary.get("new_document") and primary.get("status") == "done"
                    ), primary
                    second = (await call("sync_source", source="pilot", limit=1))[
                        "results"
                    ][0]
                    assert (
                        second["status"] == "done"
                        and second["id"] == primary["id"]
                        and not second["new_document"]
                    ), second
                    assert (await call("sync_source", source="pilot", limit=1))[
                        "results"
                    ] == []
                rows = await call(
                    "search", query="Пушкин темнице" if live else "ручей озеру"
                )
                assert len(rows) == 1, rows
                item = await call("get_item", id=rows[0]["id"], limit=10)
                assert len(item["text"]) == 10 and item["next_offset"] == 10
                more = await call("get_item", id=rows[0]["id"], offset=10)
                assert digest((item["text"] + more["text"]).encode()) == item["sha"]
                info = await call("stats")
                assert info["origins"] == (2 if live else 1)
                assert info["documents"] == {"ready": 1}
                assert (await call("search", query="ЯвноОтсутствующаяЗапись")) == []
                if live:
                    jobs = await call("jobs", status="done")
                    assert len(jobs) == 2 and len({job["job_id"] for job in jobs}) == 2
                    assert all(job["job_id"] and job["attempts"] == 1 for job in jobs)
                    assert info["queue"] == dict(
                        engine="pyjobkit", backend="sqlite", jobs={"success": 2}
                    )
                if not live:
                    from slovnica.collector import Collector
                    import zipfile

                    z = Path(td) / "sample.zip"
                    with zipfile.ZipFile(z, "w") as f:
                        f.writestr("sample.txt", "Ручей бежит к озеру.")
                    bundle = await asyncio.to_thread(Collector(s, {}).local, str(z))
                    report = await call("bundle_items", task=bundle["task"])
                    assert report["entries"][0]["doc"] == item["id"]
                    assert report["summary"]["duplicates"] == 1
                print(
                    json.dumps(
                        dict(
                            live=live,
                            tools=tools,
                            documents=info["documents"],
                            origins=info["origins"],
                            queue=info["queue"],
                            title=item["title"],
                            sha256=item["sha"],
                            bytes=item["bytes"],
                            export=s.export(Path(td) / "batch"),
                            integrity=s.audit(),
                        ),
                        ensure_ascii=False,
                    )
                )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true")
    asyncio.run(run(parser.parse_args().live))
