"""Catalog web endpoints and durable upload handling with no Internet requests."""

import asyncio
import io
import json
import os
import tempfile
import time
import unittest
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote
from uuid import uuid4
from zipfile import ZipFile

import httpx

from slovnica import desk
from slovnica.collector import Collector
from slovnica.store import Store, now
from slovnica.web import create_app

TEXT = "Лёд на озере растаял."
HEADERS = {"X-Slovnica": "1"}


class TestWeb(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.path = Path(t.name)
        env = patch.dict(
            os.environ,
            {
                "SLOVNICA_SPOOL": str(self.path / "spool"),
                "SLOVNICA_WEB_PASSWORD": "",
                "SLOVNICA_WEB_ORIGIN": "",
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(self.path)
        self.cat = Collector(self.store, {})
        self.inbox = desk.Inbox(self.cat)
        self.app = create_app(self.cat)
        self.api = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://localhost"
        )
        self.addAsyncCleanup(self.api.aclose)

    async def send(self, content=TEXT.encode(), name="Лёд.txt", **fields):
        info = quote(json.dumps({"name": name, **fields}, ensure_ascii=False))
        return await self.api.post(
            "/api/upload", content=content, headers={**HEADERS, "X-Upload-Meta": info}
        )

    async def work(self):
        self.assertTrue(await asyncio.to_thread(self.inbox.work_one))

    async def test_import_search_and_utf8(self):
        r = await self.send(
            author="Автор", year="1901", kind="letter", path="Мои/Лёд.txt"
        )
        self.assertEqual(r.status_code, 202, r.text)
        await self.work()
        result = (
            await self.api.get(
                "/api/catalog",
                params={
                    "q": "автор растая",
                    "fmt": "txt",
                    "source": "_upload",
                    "kind": "letter",
                    "order": "title",
                },
            )
        ).json()
        self.assertEqual(result["total"], 1)
        doc = result["items"][0]
        self.assertEqual(doc["origin"]["author"], "Автор")
        self.assertEqual(doc["origin"]["year"], 1901)
        base = "/api/text/" + doc["id"]
        self.assertEqual(
            (await self.api.get(base + "/download")).content, TEXT.encode()
        )
        info = (await self.api.get(base)).json()
        self.assertEqual(info["origins"][0]["meta"]["relative_path"], "Мои/Лёд.txt")
        self.assertFalse(list(self.inbox.root.iterdir()))
        self.assertEqual(self.store.export(self.path / "export")["count"], 1)

    async def test_ready_duplicate_and_undo(self):
        await self.send()
        await self.work()
        self.store.missed("archive", "Лёд")
        result = await self.send(name="Найдено.txt", gap="search-1")
        self.assertEqual(result.status_code, 202)
        await self.work()
        self.assertEqual(desk.gaps(self.store)["total"], 0)
        self.assertEqual(self.store.stats()["origins"], 2)
        self.assertEqual(desk.history(self.store)["items"][0]["outcome"]["new"], 0)
        r = await self.api.delete("/api/missing/search-1/link", headers=HEADERS)
        self.assertTrue(r.is_success)
        self.assertEqual(desk.gaps(self.store)["total"], 1)
        doc = self.store.search()[0]["id"]
        self.assertEqual(
            (
                await self.api.post(
                    "/api/missing/search-1/link/" + doc, headers=HEADERS
                )
            ).status_code,
            200,
        )
        self.assertEqual(desk.gaps(self.store, resolved=True)["items"][0]["doc"], doc)

    async def test_repeated_and_changed_bytes_same_name(self):
        for body in (TEXT, TEXT, "Изменилась редакция."):
            await self.send(body.encode())
            await self.work()
        self.assertEqual(self.store.stats()["origins"], 2)
        self.assertEqual(self.store.stats()["documents"], {"ready": 2})
        self.assertEqual(
            [x["outcome"]["new"] for x in desk.history(self.store)["items"]], [1, 0, 1]
        )

    async def test_missing_auto_and_failures(self):
        with self.store.connect(True) as db:
            db.execute(
                "insert into auto_rounds(started,status,report) values(?,?,?)",
                (time.time(), "no_match", json.dumps({"focus": "Текст песни"})),
            )
            db.execute(
                "insert into tasks(source,key,item,status,updated) values(?,?,?,?,?)",
                ("test", "k", json.dumps({"title": "Фильм"}), "no_text", now()),
            )
        items = (await self.api.get("/api/missing")).json()
        self.assertEqual(items["total"], 2)
        self.assertEqual(
            (await self.api.get("/api/missing", params={"q": "ПЕСНИ"})).json()["total"],
            1,
        )
        await self.send(gap="task-1")
        await self.work()
        self.assertEqual(self.cat.jobs("test")[0]["status"], "no_text")
        self.assertEqual(desk.gaps(self.store)["total"], 1)

    async def test_no_results_and_legacy_catalog(self):
        with patch("slovnica.collector.page", return_value=([], None)):
            for _ in range(2):
                self.assertEqual(
                    Collector(self.store, {"archive": {}}).online("archive", "Ищу"), []
                )
        self.assertEqual(desk.gaps(self.store)["total"], 1)

    async def test_multiple_texts_do_not_close_one_gap(self):
        self.store.missed("test", "Заголовок")
        f = io.BytesIO()
        with ZipFile(f, "w") as z:
            z.writestr("один.txt", TEXT)
            z.writestr("два.txt", "Другой документ.")
        r = (await self.send(f.getvalue(), "папка.zip", gap="search-1")).json()
        await self.work()
        self.assertEqual(desk.gaps(self.store)["total"], 1)
        entries = (await self.api.get("/api/bundle/" + str(r["task"]))).json()[
            "entries"
        ]
        self.assertEqual(len(entries), 2)
        self.assertIn("notice", desk.history(self.store)["items"][0]["outcome"])

    async def test_invalid_and_review_cannot_close(self):
        self.store.missed("archive", "Текст")
        await self.send(b"Not cyrillic", gap="search-1")
        await self.work()
        self.assertEqual(desk.history(self.store, state="failed")["total"], 1)
        await self.send(name="другой.txt")
        await self.work()
        doc = self.store.search()[0]["id"]
        with self.store.connect(True) as db:
            db.execute("update texts set state='review'")
        self.assertEqual(
            (
                await self.api.post(
                    "/api/missing/search-1/link/" + doc, headers=HEADERS
                )
            ).status_code,
            400,
        )
        self.assertEqual(desk.gaps(self.store)["total"], 1)
        self.assertTrue(self.store.audit()["ok"])

    async def test_bad_inputs_and_same_origin(self):
        for name in (
            "../a.txt",
            "file.mp4",
            "start.torrent",
            "/etc/one.txt",
            "bad\\file.txt",
        ):
            self.assertEqual((await self.send(name=name)).status_code, 400)
        self.assertEqual((await self.send(path="../one/Лёд.txt")).status_code, 400)
        self.assertEqual((await self.send(b"")).status_code, 400)
        self.assertEqual((await self.send(gap="task-999")).status_code, 400)
        self.assertEqual((await self.api.post("/api/upload")).status_code, 403)
        self.assertEqual(
            (
                await self.api.post(
                    "/api/upload",
                    headers={**HEADERS, "Origin": "https://elsewhere.example"},
                )
            ).status_code,
            403,
        )
        self.assertEqual(
            (
                await self.api.get(
                    "/api/summary", headers={"Host": "elsewhere.example"}
                )
            ).status_code,
            403,
        )
        self.assertEqual(
            (await self.api.get("/api/catalog?limit=10000")).status_code, 400
        )
        self.assertEqual((await self.api.get("/api/text/bad")).status_code, 404)
        self.assertFalse(list(self.inbox.root.iterdir()))

    async def test_resume_from_durable_inbox_and_bad_hash(self):
        body = TEXT.encode()
        for name, expected in [
            ("один.txt", sha256(body).hexdigest()),
            ("два.txt", "0" * 64),
        ]:
            temp = self.inbox.root / uuid4().hex
            temp.write_bytes(body)
            item, gap, _ = desk.check_metadata({"name": name})
            self.inbox.enqueue(temp, expected, item, gap)
        again = desk.Inbox(Collector(Store(self.path), {}))
        self.assertTrue(await asyncio.to_thread(again.work_one))
        self.assertTrue(await asyncio.to_thread(again.work_one))
        self.assertEqual(desk.history(self.store, state="done")["total"], 1)
        self.assertEqual(desk.history(self.store, state="failed")["total"], 1)
        self.assertFalse(list(again.root.iterdir()))

    async def test_authentication_and_static(self):
        self.assertIn("Словница", (await self.api.get("/")).text)
        self.assertTrue((await self.api.get("/app.js")).is_success)
        self.assertEqual((await self.api.get("/sources.json")).status_code, 404)
        with patch.dict(os.environ, {"SLOVNICA_WEB_ORIGIN": "https://books.example"}):
            with self.assertRaises(ValueError):
                create_app(self.cat)
            with patch.dict(os.environ, {"SLOVNICA_WEB_PASSWORD": "test-password"}):
                app = create_app(self.cat)
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="https://books.example",
                ) as client:
                    self.assertEqual((await client.get("/")).status_code, 401)
                    self.assertEqual(
                        (
                            await client.get("/", auth=("slovnica", "test-password"))
                        ).status_code,
                        200,
                    )
