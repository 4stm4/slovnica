"""HTTP contract for Ollama and real queue transactions, without any LAN calls."""

import json
import os
import tempfile
import threading
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from slovnica.collector import Collector
from slovnica.model import Ollama, ModelError, check, collect
from slovnica.store import Store
from slovnica.network import Result

PLAN = {"searches": [{"source": "wikisource", "query": "Узник (Пушкин)"}]}
PICK = {"ids": [1]}


@contextmanager
def fake_ollama(replies):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, body))
            response = replies.pop(0)
            if type(response) is int:
                return self.send_error(response)
            content = (
                response
                if isinstance(response, str)
                else json.dumps(response, ensure_ascii=False)
            )
            envelope = (
                {"response": content}
                if self.path == "/api/generate"
                else {"message": {"content": content}}
            )
            encoded = json.dumps({**envelope, "done": True}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        runner = threading.Thread(
            target=server.serve_forever, args=(0.02,), daemon=True
        )
        runner.start()
        try:
            with patch.dict(
                os.environ,
                SLOVNICA_OLLAMA_URL="http://127.0.0.1:" + str(server.server_port),
                SLOVNICA_MODEL="fixture:local",
            ):
                yield calls
        finally:
            server.shutdown()
            runner.join(timeout=2)


class TestModel(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.urls = []
        self.cfg = {
            "wikisource": {"adapter": "wikisource", "hosts": ["ru.wikisource.org"]},
            "subs": {
                "adapter": "list",
                "hosts": ["example.org"],
                "kind": "transcript",
                "items": [
                    {"title": "Видео", "url": "https://example.org/c.mp4"},
                    {
                        "title": "Река",
                        "url": "https://example.org/c.srt",
                        "meta": {"episode": 3, "secret": "private"},
                    },
                    {"title": "Сторонняя ссылка", "url": "https://other.org/d.txt"},
                ],
            },
        }
        self.c = Collector(Store(home.name), self.cfg, self.net)

    def net(self, url, source):
        self.urls.append(url)
        if "/w/api.php" in url:
            data = {
                "query": {
                    "search": [
                        {"pageid": 1, "title": "Узник (Пушкин)"},
                        {"pageid": 2, "title": "Узник (Лермонтов)"},
                    ]
                }
            }
            return Result(json.dumps(data).encode(), "application/json", url=url)
        if url.endswith(".srt"):
            return Result(
                "1\n00:00:05,000 --> 00:00:07,000\nНа реке тихо.".encode(),
                "text/plain",
                url=url,
            )
        return Result(
            '<div class="mw-parser-output"><p>Исходный текст для теста.</p></div>'.encode(),
            "text/html",
            url=url,
        )

    def test_model_check_chat_and_compatibility(self):
        with fake_ollama([{"ids": [2]}, 405, 400, {"ids": [2]}]) as calls:
            self.assertTrue(check()["ok"])
            self.assertEqual(check()["endpoint"], "generate")
            self.assertEqual(calls[-1][1]["format"], "json")
            self.assertEqual(calls[0][1]["model"], "fixture:local")
            self.assertFalse(calls[0][1]["stream"])
            self.assertEqual(self.urls, [])

    def test_model_selection_no_repeat(self):
        with fake_ollama([PLAN, {"ids": [2, 2]}, PLAN, {"ids": [2]}]) as calls:
            first = collect(self.c, "Выбери Лермонтова", 2)
            second = collect(self.c, "Выбери Лермонтова", 2)
            self.assertEqual(first["selected"][0]["title"], "Узник (Лермонтов)")
            self.assertEqual(first["new_documents"], 1)
            self.assertEqual(second["new_documents"], 0)
            self.assertEqual(
                first["results"][0]["job_id"], second["results"][0]["job_id"]
            )
            self.assertEqual(self.c.store.stats()["queue"]["jobs"], {"success": 1})
            self.assertEqual(len([u for u in self.urls if "/wiki/" in u]), 1)
            self.assertNotIn("Исходный текст", json.dumps(calls, ensure_ascii=False))
            self.assertNotIn("https://", json.dumps(calls, ensure_ascii=False))

    def test_preview_no_queue(self):
        with fake_ollama([PLAN, PICK]):
            answer = collect(self.c, "Узник", preview=True)
        self.assertEqual(len(answer["selected"]), 1)
        self.assertEqual(self.c.jobs(), [])
        self.assertEqual(len(self.urls), 1)

    def test_untrusted_output_does_not_start_download(self):
        for out in (
            {"ids": [0]},
            {"ids": [3]},
            {"ids": [True]},
            {"ids": [1, 2]},
            {"ids": [1], "url": "https://bad.invalid/"},
            "просто текст",
        ):
            with fake_ollama([PLAN, out]), self.assertRaises(ModelError):
                collect(self.c, "Узник", limit=1)
        self.assertFalse(self.c.jobs())
        self.assertTrue(all("/w/api.php" in url for url in self.urls))

    def test_no_model_fallback_to_blind_download(self):
        with fake_ollama([503]), self.assertRaises(ModelError):
            collect(self.c, "Задание")
        with fake_ollama([PLAN]), self.assertRaises(ModelError):
            collect(self.c, "Узник", sources=["subs"])
        with (
            fake_ollama(
                [
                    {
                        "searches": [
                            {"source": "wikisource", "query": "https://unknown.org"}
                        ]
                    }
                ]
            ),
            self.assertRaises(ModelError),
        ):
            collect(self.c, "Узник")
        self.assertEqual(self.urls, [])
        self.assertFalse(self.c.jobs())

    def test_subtitles_no_media_or_other_hosts(self):
        with fake_ollama(
            [{"searches": [{"source": "subs", "query": "Река"}]}, PICK]
        ) as calls:
            res = collect(self.c, "Субтитры к третьей серии", sources=["subs"])
        self.assertEqual(res["candidates"], 1)
        self.assertEqual(res["new_documents"], 1)
        self.assertEqual(self.urls, ["https://example.org/c.srt"])
        self.assertNotIn("private", json.dumps(calls))

    def test_no_match(self):
        with fake_ollama([PLAN, {"ids": []}]):
            res = collect(self.c, "Иное стихотворение")
        self.assertEqual(res["results"], [])
        self.assertEqual(self.c.jobs(), [])

    def test_input_bounds(self):
        for args in (
            {"limit": 0},
            {"limit": 11},
            {"sources": []},
            {"sources": ["bad"]},
        ):
            with self.assertRaises(ValueError):
                collect(self.c, "Лермонтов", **args)
        with (
            patch.dict(os.environ, SLOVNICA_OLLAMA_URL="http://user:pass@example.org"),
            self.assertRaises(ModelError),
        ):
            Ollama()
