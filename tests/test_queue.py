"""Real SQLBackend, Worker and SQLite. Only network traffic is simulated."""

import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
from pathlib import Path
from threading import Barrier
from unittest.mock import patch
from urllib.error import HTTPError
from uuid import UUID

from slovnica.__main__ import run_worker
from slovnica.collector import Collector
from slovnica.network import Result
from slovnica.queue import KIND
from slovnica.store import Store

BASE = "https://library.example.org/"
SOURCES = {
    "web": {
        "adapter": "list",
        "hosts": ["library.example.org"],
        "enabled": False,
        "items": [],
    }
}
TEXT = "Там шумел лес."


class TestQueue(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.calls = []
        self.error = None
        self.restart()

    def restart(self):
        self.store = Store(self.root)
        self.c = Collector(self.store, SOURCES, self.net)

    def net(self, url, source):
        self.calls.append(url)
        if self.error:
            raise self.error
        return Result(TEXT.encode(), "text/plain", url=url)

    def fetch(self, path="a.txt", **opts):
        return self.c.fetch("web", BASE + path, "Осень", **opts)

    def history(self):
        with self.store.connect() as c:
            return [
                dict(r) for r in c.execute("SELECT * FROM job_tasks ORDER BY rowid")
            ]

    def accelerate(self):
        # Move only the queue timestamp. The catalog status must follow the backend.
        with self.store.connect(True) as c:
            c.execute(
                "UPDATE job_tasks SET scheduled_for='2001-01-01 00:00:00.000000' WHERE status='queued'"
            )

    def test_refresh_and_request_idempotency(self):
        first = self.fetch()
        self.restart()
        self.assertEqual(first["job_id"], self.fetch()["job_id"])
        self.assertEqual(self.calls, [BASE + "a.txt"])
        second = self.fetch(refresh=True)
        self.assertNotEqual(first["job_id"], second["job_id"])
        self.assertEqual(first["id"], second["id"])
        self.assertFalse(second["new_document"])
        self.assertEqual(len(self.history()), 2)
        for job in self.history():
            UUID(job["id"])
            self.assertEqual(
                (job["kind"], job["status"], job["attempts"]), (KIND, "success", 1)
            )
            self.assertEqual(
                set(json.loads(job["payload"])), {"task", "previous", "generation"}
            )
        self.assertEqual(self.store.stats()["origins"], 1)

    def test_retry_delay_persists_then_disabled_source_finishes(self):
        self.error = TimeoutError("временный сбой")
        a = self.fetch()
        self.assertEqual(a["status"], "retry")
        self.assertAlmostEqual(a["due"] - time.time(), 120, delta=4)
        self.restart()
        self.assertEqual(self.fetch()["attempts"], 1)
        self.assertEqual(len(self.calls), 1)
        self.accelerate()
        self.error = None
        with redirect_stdout(io.StringIO()):
            self.assertEqual(run_worker(self.c, 1, 1, once=True), 0)
        done = self.c.jobs(status="done")[0]
        self.assertEqual((done["job_id"], done["attempts"]), (a["job_id"], 2))
        self.assertEqual(self.store.stats()["queue"]["jobs"], {"success": 1})
        self.assertEqual(self.store.stats()["progress"], [])
        self.assertEqual(len(self.calls), 2)

    def test_exhaustion_then_manual_retry(self):
        self.error = ConnectionError("сеть недоступна")
        for delay in (120, 240, 480):
            res = self.fetch()
            self.assertEqual(res["status"], "retry")
            self.assertAlmostEqual(res["due"] - time.time(), delay, delta=4)
            self.accelerate()
        a = self.fetch()
        self.assertEqual(a["status"], "failed")
        self.assertEqual(self.fetch()["attempts"], 4)
        self.assertEqual(len(self.calls), 4)
        self.error = None
        b = self.c.retry(a["task"])
        self.assertEqual((b["status"], b["attempts"]), ("done", 1))
        self.assertNotEqual(a["job_id"], b["job_id"])
        self.assertEqual([r["status"] for r in self.history()], ["failed", "success"])

    def test_manual_retry_replaces_delayed_job(self):
        self.error = ConnectionError("обрыв")
        first = self.fetch()
        self.error = None
        self.assertEqual(self.c.retry(first["task"])["status"], "done")
        self.assertEqual(
            [r["status"] for r in self.history()], ["cancelled", "success"]
        )
        self.assertEqual(len(self.calls), 2)

    def test_404_and_media(self):
        self.error = HTTPError(BASE, 404, "missing", {}, None)
        self.assertEqual(self.fetch()["status"], "failed")
        self.assertEqual(self.fetch()["status"], "failed")
        self.assertEqual(self.fetch("a.mp4")["status"], "no_text")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.history()), 1)
        self.assertEqual(self.history()[0]["status"], "failed")

    def test_concurrent_workers_same_item(self):
        barrier = Barrier(5)

        def one(_):
            c = Collector(self.store, SOURCES, self.net)
            barrier.wait(timeout=10)
            return c.fetch("web", BASE + "a.txt", "Осень")

        with ThreadPoolExecutor(5) as pool:
            replies = list(pool.map(one, range(5)))
        self.assertEqual(len({x["job_id"] for x in replies}), 1)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.store.stats()["queue"]["jobs"], {"success": 1})
        self.assertEqual(self.store.stats()["origins"], 1)

    def test_worker_respects_batch_on_resume(self):
        ids = self.c.register(
            "web", [{"url": BASE + str(i) + ".txt", "title": "Глава"} for i in range(3)]
        )
        with (
            patch("slovnica.queue.Worker.run", side_effect=InterruptedError),
            self.assertRaises(InterruptedError),
        ):
            self.c.work_many(ids)
        self.assertEqual(len(self.history()), 3)
        self.restart()
        self.assertEqual(self.fetch("explicit.txt")["status"], "done")
        self.assertEqual(self.calls, [BASE + "explicit.txt"])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(run_worker(self.c, 1, 1, once=True), 0)
        self.assertEqual(self.calls, [BASE + "explicit.txt", BASE + "0.txt"])
        self.assertEqual(
            self.store.stats()["queue"]["jobs"], {"queued": 2, "success": 2}
        )

    def crash(self, after_commit):
        # Hard process termination, including a real SQLite WAL and a leased job.
        code = """
import os,sys,json
from pathlib import Path
from slovnica.network import Result
from slovnica.store import Store
from slovnica.collector import Collector
store=Store(sys.argv[1])
put=store.put
def stop(*args,**kwargs):
    if sys.argv[2]=="1":
        put(*args,**kwargs)
    os._exit(71)
store.put=stop
def get(url,src):
    return Result("Там шумел лес.".encode(),"text/plain",url=url)
Collector(store,json.loads(sys.argv[3]),get).fetch("web",sys.argv[4],"Осень")
"""
        ret = subprocess.run(
            [
                sys.executable,
                "-c",
                code,
                str(self.root),
                str(int(after_commit)),
                json.dumps(SOURCES),
                BASE + "a.txt",
            ],
            check=False,
            cwd=Path(__file__).resolve().parents[1],
            timeout=40,
        )
        self.assertEqual(ret.returncode, 71)
        self.restart()
        a = self.c.jobs()[0]
        self.assertEqual(a["status"], "running")
        self.assertEqual(self.fetch()["status"], "running")
        self.assertFalse(self.calls)
        with self.store.connect(True) as c:
            c.execute("UPDATE job_tasks SET lease_until='2001-01-01 00:00:00.000000'")
        b = self.fetch()
        self.assertEqual(b["status"], "done")
        self.assertEqual(a["job_id"], b["job_id"])
        self.assertEqual(b["attempts"], 2)
        self.assertEqual(len(self.calls), 0 if after_commit else 1)
        self.assertEqual(len(self.history()), 1)
        self.assertEqual(self.store.stats()["origins"], 1)
        self.assertEqual(self.store.export(self.root / "batch")["count"], 1)
        self.assertTrue(self.store.audit()["ok"])

    def test_crash_after_commit_before_ack(self):
        self.crash(True)

    def test_crash_before_commit(self):
        self.crash(False)

    def test_legacy_migration(self):
        self.c.register("web", [{"url": BASE + "a.txt", "title": "Осень"}])
        item = self.c.jobs()[0]
        legacy = self.root / "legacy"
        legacy.mkdir()
        with closing(sqlite3.connect(legacy / "catalog.sqlite3")) as c, c:
            c.execute("""create table tasks(id integer primary key,source text not null,
                key text not null,item text not null,status text not null,attempts integer default 0,
                due real default 0,error text,doc text,updated text,unique(source,key))""")
            c.execute(
                "insert into tasks values(1,?,?,?,?,2,0,null,'prior-version',null)",
                ("web", item["key"], json.dumps(item["item"]), "retry"),
            )
            c.execute(
                "insert into tasks values(2,?,?,?,?,1,0,null,'existing',null)",
                ("web", "old-key", json.dumps(item["item"]), "done"),
            )
        self.root = legacy
        self.restart()
        self.assertEqual(self.c.work(2)["id"], "existing")
        res = self.c.work(1)
        self.assertEqual((res["status"], res["attempts"]), ("done", 3))
        self.assertEqual(self.history()[0]["max_attempts"], 2)
        self.assertEqual(self.calls, [BASE + "a.txt"])
        self.assertEqual(self.store.stats()["tasks"], {"done": 2})
        self.assertEqual(len(self.history()), 1)
