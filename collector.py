from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from pathlib import Path
from contextlib import nullcontext
from urllib.parse import urlsplit

from .formats import MEDIA, digest, suffix
from .network import HTTP, describe, page, admitted
from .queue import process, task_row
from .store import Store, jsonline, now


class Collector:
    def __init__(self, store, sources, net=None):
        self.store = store
        if {"_local", "_upload"}.intersection(sources):
            raise ValueError("Имена _local и _upload зарезервированы")
        self.sources = sources
        self.net = net or HTTP()

    @classmethod
    def configured(cls):
        root = Path(os.getenv("SLOVNICA_HOME", "./data"))
        objects = os.getenv("SLOVNICA_OBJECTS")
        if objects and not Path(objects).is_dir():
            raise ValueError("Проверьте, подключено ли хранилище SLOVNICA_OBJECTS")
        cfg = Path(os.getenv("SLOVNICA_SOURCES", "sources.json"))
        return cls(Store(root, objects), json.loads(cfg.read_text(encoding="utf-8")))

    def source(self, name):
        if name not in self.sources:
            raise ValueError("Неизвестный источник")
        return self.sources[name]

    def register(
        self,
        name,
        items,
        marker=None,
        move_cursor=False,
        force=False,
        expected=None,
        *,
        connection=None,
    ):
        source = self.source(name)
        ids = []
        with (
            self.store.connect(True) if connection is None else nullcontext(connection)
        ) as c:
            if move_cursor:
                actual = c.execute(
                    "select marker from progress where source=?", (name,)
                ).fetchone()
                if (actual[0] if actual else None) != expected:
                    return []
            for raw in items:
                skip = ""
                try:
                    item = describe(name, source, raw)
                    if not isinstance(item["meta"], dict):
                        raise TypeError("meta должен быть словарём")
                    if not admitted(item["url"], source) and not (
                        name in {"_local", "_upload"}
                        and source.get("allowed") == item["url"]
                    ):
                        raise ValueError("URL вне реестра")
                    if item["skip"] or suffix(item["url"]) in MEDIA:
                        skip = "no_text"
                except (ValueError, TypeError, AttributeError, KeyError) as err:
                    item = {"source": name, "raw": raw, "reason": str(err)}
                    skip = "invalid"
                encoded = jsonline(item)
                key = digest(encoded.encode())
                c.execute(
                    "insert or ignore into tasks(source,key,item,status,updated) values(?,?,?,?,?)",
                    (name, key, encoded, skip or "queued", now()),
                )
                if not skip and force:
                    c.execute(
                        """update tasks set status='queued',attempts=0,due=0,error=NULL,doc=NULL,
                        generation=generation+1,job_id=NULL where source=? and key=?
                        and status in ('done','failed','retry')""",
                        (name, key),
                    )
                ids.append(
                    c.execute(
                        "select id from tasks where source=? and key=?", (name, key)
                    ).fetchone()[0]
                )
            if move_cursor:
                c.execute(
                    "insert or replace into progress values(?,?,?)",
                    (name, jsonline(marker), now()),
                )
        return list(dict.fromkeys(ids))

    def work_many(self, ids):
        return asyncio.run(process(self, list(dict.fromkeys(ids)))) if ids else []

    def work(self, task):
        return self.work_many([task])[0]

    def download(self, task, lease):
        row = task_row(self.store, task)
        if row["job_id"] != lease[0]:
            raise ValueError("Задание уже заменено")
        # The document may already be committed if a process died before acknowledgement.
        if row["doc"]:
            doc = self.store.get(row["doc"], limit=0)
            return {
                "id": doc["id"],
                "state": doc["state"],
                "new_document": False,
                "new_origin": False,
            }
        item = json.loads(row["item"])
        from .ingest import ingest

        src = self.source(row["source"])
        with self.store.connect() as db:
            cached = db.execute(
                "select summary from bundles where job=?", (lease[0],)
            ).fetchone()
            if cached and cached[0]:
                summary = json.loads(cached[0])
                if summary["saved"]:
                    return {
                        "id": None,
                        "bundle": summary,
                        "new_document": False,
                        "new_documents": 0,
                    }
        return ingest(self, item, src, lease)

    def local(self, address, refresh=False, charset=""):
        """Only available to the operator invoking the process directly."""
        if address.startswith("magnet:?"):
            url, title = address, "Раздача"
        else:
            path = Path(address).expanduser().resolve(strict=True)
            if not path.is_file():
                raise ValueError("Ожидается файл")
            url, title = path.as_uri(), path.name
        cat = Collector(self.store, {}, self.net)
        cat.sources["_local"] = {
            "adapter": "_local",
            "hosts": [],
            "allowed": url,
            "kind": "book",
        }
        ids = cat.register(
            "_local", [dict(url=url, title=title, charset=charset)], force=refresh
        )
        return cat.work(ids[0])

    def fetch(
        self, name, url, title, fmt="auto", kind="text", refresh=False, meta=None
    ):
        source = self.source(name)
        if not admitted(url, source):
            raise ValueError("Сначала зарегистрируйте хост в sources.json")
        if source["adapter"] in ("wikisource", "mediawiki"):
            if not urlsplit(url).path.startswith("/wiki/"):
                raise ValueError("Ожидается ссылка на страницу /wiki/")
            fmt = "wiki"
        ids = self.register(
            name,
            [
                {
                    "url": url,
                    "title": title,
                    "format": fmt,
                    "kind": kind,
                    "meta": meta or {},
                }
            ],
            force=refresh,
        )
        return self.work(ids[0])

    def online(self, name, query, limit=3):
        if not 1 <= limit <= 10:
            raise ValueError("Допустимо от 1 до 10 результатов")
        items, _ = page(self.net, self.source(name), None, limit, query)
        if not items:
            self.store.missed(name, query)
        ids = self.register(name, items)
        return self.work_many(ids)

    def check_capacity(self):
        # Keep free space for SQLite transactions and other applications.
        reserve = int(os.environ.get("SLOVNICA_RESERVE_MIB", "256")) * 1024 * 1024
        if any(
            shutil.disk_usage(p).free < reserve
            for p in (self.store.home, self.store.objects)
        ):
            raise OSError("Достигнут резерв дискового пространства. Очередь сохранена.")

    def pending_ids(self, name, limit):
        with self.store.connect() as c:
            return [
                r[0]
                for r in c.execute(
                    """select id from tasks where source=? and
                status in ('queued','retry','running') and due<=? order by id limit ?""",
                    (name, time.time(), limit),
                )
            ]

    def sync(self, name, limit=10, refresh=False):
        if not 1 <= limit <= 100:
            raise ValueError("Допустимо от 1 до 100 заданий")
        source = self.source(name)
        pending = self.pending_ids(name, limit)
        with self.store.connect() as c:
            current = c.execute(
                "select marker from progress where source=?", (name,)
            ).fetchone()
        old = current[0] if current else None
        cursor = json.loads(old) if old else None
        token = cursor["next"] if cursor else None
        force = refresh or bool(cursor and cursor.get("force"))
        report = []
        if refresh:
            token = None
        elif pending:
            report = self.work_many(pending)
        if len(report) < limit and (not old or token is not None or refresh):
            items, nextpage = page(self.net, source, token, limit - len(report))
            marker = {"next": nextpage, "force": force} if nextpage else None
            ids = self.register(name, items, marker, True, force, old)
            for result in self.work_many(ids[: limit - len(report)]):
                if "new_document" in result or result["status"] != "done":
                    report.append(result)
        with self.store.connect() as c:
            new = c.execute(
                "select marker from progress where source=?", (name,)
            ).fetchone()
            totals = dict(
                c.execute(
                    "select status,count(*) from tasks where source=? group by status",
                    (name,),
                )
            )
        return {
            "source": name,
            "end_of_listing": bool(new and json.loads(new[0]) is None),
            "tasks": totals,
            "results": report,
        }

    def jobs(self, name="", status="", limit=30, offset=0):
        if not 1 <= limit <= 200 or offset < 0:
            raise ValueError("Недопустимый размер страницы")
        with self.store.connect() as c:
            rows = c.execute(
                """select * from tasks where (?='' or source=?) and
                (?='' or status=?) order by id limit ? offset ?""",
                (name, name, status, status, limit, offset),
            )
            return [{**dict(r), "item": json.loads(r["item"])} for r in rows]

    def retry(self, task):
        row = task_row(self.store, task)
        if row["source"] == "_upload":
            raise ValueError("Повторите загрузку файла через веб-интерфейс")
        if row["source"] == "_local":
            if row["status"] not in ("failed", "retry"):
                raise ValueError("Задание не ожидает повторной попытки")
            item = json.loads(row["item"])
            from urllib.request import url2pathname

            address = item["url"]
            if address.startswith("file:"):
                address = url2pathname(urlsplit(address).path)
            return self.local(address, refresh=True, charset=item.get("charset", ""))
        with self.store.connect(True) as c:
            changed = c.execute(
                """update tasks set status='queued',due=0,attempts=0,error=NULL,doc=NULL,
                generation=generation+1,job_id=NULL
                where id=? and status in ('failed','retry')""",
                (task,),
            ).rowcount
        if not changed:
            raise ValueError("Задание не ожидает повторной попытки")
        return self.work(task)
