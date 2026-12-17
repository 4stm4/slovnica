"""Manual acquisitions and links to unsuccessful searches. No arbitrary path inputs."""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from urllib.parse import quote

from .bundles import kind, maximum, safe
from .collector import Collector
from .formats import PACKED, SUFFIXES
from .network import LIMIT
from .store import jsonline, now

EXTENSIONS = sorted(set(SUFFIXES) - {".torrent"})
KINDS = {
    "book": "Книга",
    "poetry": "Поэзия",
    "literature": "Литература",
    "textbook": "Учебник",
    "article": "Статья",
    "subtitle": "Субтитры",
    "transcript": "Расшифровка",
    "letter": "Письмо",
    "web": "Веб-страница",
    "text": "Другой текст",
}

# Keep original acquisition outcomes intact, including old releases and failed searches.
GAPS = """
with gaps(key,title,source,reason,detail,created) as (
 select 'task-'||id,
 coalesce(json_extract(item,'$.title'),json_extract(item,'$.raw.title'),'Задание № '||id),
 source,status,coalesce(error,json_extract(item,'$.reason')),updated
 from tasks where status in ('failed','no_text','invalid','retry') and source!='_upload'
 union all
 select 'round-'||id,json_extract(report,'$.focus'),
 coalesce(json_extract(report,'$.searches[0].source'),'_model'),status,
 json_extract(report,'$.searches[0].query'),strftime('%Y-%m-%dT%H:%M:%SZ',started,'unixepoch')
 from auto_rounds where status in ('no_candidates','no_match','search_error')
 and length(json_extract(report,'$.focus'))>0
 union all
 select 'search-'||id,title,source,'empty',null,created from misses
), results as (
 select g.*,f.doc,f.linked,t.title linked_title from gaps g left join filled f on g.key=f.gap
 left join texts t on t.id=f.doc
)
"""


def gap_row(db, key):
    row = db.execute(GAPS + "select * from results where key=?", (key,)).fetchone()
    if not row:
        raise ValueError("Этой позиции больше нет в списке")
    return row


def link(db, key, doc):
    row = gap_row(db, key)
    if not doc:
        db.execute("delete from filled where gap=?", (key,))
        return
    if row["doc"] and row["doc"] != doc:
        raise ValueError("Позиция уже связана с другим текстом")
    if not db.execute(
        "select 1 from texts where id=? and state='ready'", (doc,)
    ).fetchone():
        raise ValueError("Выберите готовый текст из каталога")
    db.execute("insert or ignore into filled values(?,?,?)", (key, doc, now()))


def page(db, base, where, args, orderby, limit, offset):
    db.create_function("casefold", 1, lambda x: str(x or "").casefold())
    sql = base + "select * from results where " + where
    total = db.execute("select count(*) from (" + sql + ")", args).fetchone()[0]
    rows = db.execute(
        sql + " order by " + orderby + " limit ? offset ?", (*args, limit, offset)
    )
    return {"total": total, "items": [dict(r) for r in rows]}


def gaps(store, q="", resolved=False, limit=20, offset=0):
    with store.connect() as db:
        db.execute("begin")
        return page(
            db,
            GAPS,
            "(doc is not null)=? and instr(casefold(title||' '||source||' '||coalesce(detail,'')),?)>0",
            (resolved, q.casefold()),
            "created desc,key",
            limit,
            offset,
        )


def summary(store):
    with store.connect() as db:
        return {
            "count": db.execute("select count(*) from texts").fetchone()[0],
            "missing": db.execute(
                GAPS + "select count(*) from results where doc is null"
            ).fetchone()[0],
            "pending": db.execute(
                "select count(*) from uploads where finished is null"
            ).fetchone()[0],
            "sources": [
                r[0]
                for r in db.execute(
                    "select distinct source from origins order by source"
                )
            ],
            "kinds": [
                r[0]
                for r in db.execute("select distinct kind from origins order by kind")
            ],
            "formats": [
                r[0]
                for r in db.execute(
                    "select distinct format from origins order by format"
                )
            ],
            "extensions": EXTENSIONS,
            "types": KINDS,
            "max": maximum(),
        }


UPLOADS = """
with results as (
 select u.id,u.task,u.submitted,u.finished,u.gap,u.outcome,
 case when u.finished is null then t.status else json_extract(u.outcome,'$.status') end status,
 case when u.finished is null then t.error else json_extract(u.outcome,'$.error') end error,
 case when u.finished is null then t.doc else json_extract(u.outcome,'$.doc') end doc,
 json_extract(t.item,'$.meta.filename') filename,json_extract(t.item,'$.title') title,
 (b.job is not null and (u.finished is null or json_extract(u.outcome,'$.job')=t.job_id)) bundled,
 case when u.finished is null then b.summary else json_extract(u.outcome,'$.summary') end summary from uploads u join tasks t on t.id=u.task
 left join bundles b on b.job=t.job_id
)
"""


def history(store, q="", state="", limit=20, offset=0):
    with store.connect() as db:
        db.execute("begin")
        where = {
            "": "1",
            "pending": "finished is null",
            "done": "finished is not null and status='done'",
            "failed": "finished is not null and status!='done'",
        }.get(state)
        if not where:
            raise ValueError("Неизвестный статус")
        result = page(
            db,
            UPLOADS,
            where + " and instr(casefold(title||' '||filename),?)>0",
            (q.casefold(),),
            "id desc",
            limit,
            offset,
        )
        for r in result["items"]:
            for col in ("summary", "outcome"):
                r[col] = json.loads(r[col] or "null")
        return result


def check_metadata(data):
    if not isinstance(data, dict):
        raise ValueError("Некорректное описание")

    def field(key, cap):
        s = data.get(key, "")
        if not isinstance(s, str) or len(s) > cap or any(ord(x) < 32 for x in s):
            raise ValueError("Проверьте название и поля файла")
        return s.strip()

    name = field("name", 255)
    if not safe(name) or "/" in name or Path(name).suffix.lower() not in EXTENSIONS:
        raise ValueError("Нужен текстовый файл, книга или поддерживаемый архив")
    charset = field("charset", 20)
    if charset not in ("", "windows-1251", "koi8-r", "utf-8"):
        raise ValueError("Неизвестная кодировка")
    year = field("year", 4)
    if year and not re.fullmatch(r"[0-9]{1,4}", year):
        raise ValueError("Проверьте год")
    file_format = kind(name)
    category = field("kind", 24) or (
        {
            "srt": "subtitle",
            "vtt": "subtitle",
            "ass": "subtitle",
            "ttml": "subtitle",
            "segments": "transcript",
            "html": "web",
            "webarchive": "web",
            "warc": "web",
            "txt": "text",
        }.get(file_format, "book")
    )
    if category not in KINDS:
        raise ValueError("Неизвестный вид текста")
    meta = dict(filename=name)
    if relative := field("path", 600):
        if not safe(relative) or Path(relative).name != name:
            raise ValueError("Некорректный путь в папке")
        meta["relative_path"] = relative
    if author := field("author", 180):
        meta["author"] = author
    if year:
        meta["year"] = int(year)
    item = dict(
        title=field("title", 300) or Path(name).stem,
        kind=category,
        charset=charset,
        meta=meta,
    )
    return item, field("gap", 48), maximum() if file_format in PACKED else LIMIT


class Inbox:
    """Persist staged bytes until the shared PyJobKit job reaches a final state."""

    def __init__(self, catalog):
        self.store = catalog.store
        self.root = (
            Path(os.environ.get("SLOVNICA_SPOOL", self.store.home / "spool")).resolve()
            / "inbox"
        )
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)

    def client(self, url, path):
        c = Collector(self.store, {})
        c.sources["_upload"] = dict(adapter="_upload", hosts=[], allowed=url, path=path)
        return c

    def enqueue(self, path, sha, item, gap):
        url = "upload://" + sha + "/" + quote(item["meta"]["filename"], safe="")
        client = self.client(url, path)
        with self.store.connect(True) as db:
            if gap and gap_row(db, gap)["doc"]:
                raise ValueError("Эта позиция уже заполнена")
            task = client.register(
                "_upload", [{**item, "url": url}], force=False, connection=db
            )[0]
            current = db.execute(
                "select status from tasks where id=?", (task,)
            ).fetchone()[0]
            if current in ("invalid", "no_text"):
                raise ValueError("Недопустимый файл")
            if current == "failed":
                if db.execute(
                    "select 1 from uploads where task=? and finished is null", (task,)
                ).fetchone():
                    raise ValueError("Дождитесь завершения предыдущей обработки")
                client.register(
                    "_upload", [{**item, "url": url}], force=True, connection=db
                )
            reused = (
                current == "done"
                or db.execute(
                    "select 1 from uploads where task=? and finished is null", (task,)
                ).fetchone()
                is not None
            )
            uid = db.execute(
                """insert into uploads(task,blob,gap,submitted,reused)
                values(?,?,?,?,?)""",
                (task, path.name, gap or None, now(), reused),
            ).lastrowid
        return dict(id=uid, task=task)

    def work_one(self):
        with self.store.connect() as db:
            row = db.execute(
                """select u.*,t.item,t.status from uploads u join tasks t on u.task=t.id
              where u.finished is null and (t.status in ('done','failed') or t.due<=?)
              order by u.id limit 1""",
                (time.time(),),
            ).fetchone()
        if not row:
            return False
        if not re.fullmatch(r"[0-9a-f]{32}", row["blob"]):
            raise ValueError("Неизвестный файл")
        path = self.root / row["blob"]
        client = self.client(json.loads(row["item"])["url"], path)
        r = client.work(row["task"])
        if r["status"] not in ("done", "failed"):
            return False
        with self.store.connect(True) as db:
            # A second server can see the same task before the queue has acknowledged it.
            if db.execute(
                "select finished from uploads where id=?", (row["id"],)
            ).fetchone()[0]:
                return True
            doc = r.get("id")
            count = int(bool(doc))
            new = int(bool(r.get("new_document")))
            if bundle := r.get("bundle"):
                count = bundle["unique_texts"]
                new = bundle["new_documents"]
                if count == 1:
                    doc = db.execute(
                        "select doc from members where job=? and doc is not null limit 1",
                        (r["job_id"],),
                    ).fetchone()[0]
            if row["reused"]:
                new = 0
            bundle_row = db.execute(
                "select summary from bundles where job=?", (r.get("job_id"),)
            ).fetchone()
            decision = {
                "total": count,
                "new": new,
                "doc": doc,
                "job": r.get("job_id"),
                "status": r["status"],
                "error": r.get("error"),
                "summary": json.loads(bundle_row[0])
                if bundle_row and bundle_row[0]
                else None,
            }
            if row["gap"] and r["status"] == "done":
                if count == 1 and not r.get("bundle", {}).get("rejected"):
                    try:
                        link(db, row["gap"], doc)
                        decision["linked"] = True
                    except ValueError as exc:
                        decision["notice"] = str(exc)
                else:
                    decision["notice"] = "Уточните нужный текст в разделе «Не найдено»."
            db.execute(
                "update uploads set finished=?,outcome=? where id=?",
                (now(), jsonline(decision), row["id"]),
            )
        path.unlink(missing_ok=True)
        return True
