import subprocess, os, sys, socket, asyncio, tempfile, time
from mcp.client.streamable_http import streamable_http_client
from mcp import ClientSession
import httpx


async def probe():
    async with httpx.AsyncClient(trust_env=False) as http:
        async with streamable_http_client(
            "http://127.0.0.1:8769/mcp", http_client=http
        ) as (read, write, _):
            async with ClientSession(read, write) as s:
                await s.initialize()
                t = await s.list_tools()
                assert len(t.tools) == 13
                result = await s.call_tool("stats", {})
                assert not result.isError and result.structuredContent["origins"] == 0
                print("MCP Streamable HTTP OK", len(t.tools))


with tempfile.TemporaryDirectory() as d:
    p = subprocess.Popen(
        [sys.executable, "-m", "slovnica", "serve"],
        env={**os.environ, "SLOVNICA_HOME": d, "SLOVNICA_OBJECTS": ""},
    )
    try:
        for _ in range(60):
            if p.poll() is not None:
                raise RuntimeError("MCP server stopped")
            try:
                with socket.create_connection(("127.0.0.1", 8769), timeout=0.4):
                    break
            except OSError:
                time.sleep(0.15)
        asyncio.run(probe())
    finally:
        p.terminate()
        p.wait(timeout=10)
