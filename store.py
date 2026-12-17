"""Local transactional registry and immutable text objects."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import tempfile
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import blake2b
from pathlib import Path

from .formats import digest, normalized, text_id
from .queue import install

def now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")

def jsonline(obj):
    return (
        json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        + "\n"
    )

def anchors(text):
    # Sparse, reproducible winnowing over word shingles. A hit is only a review signal.
    tokens = re.findall(r"\w+|[^\s\w]", normalized(text))
    if len(tokens) < 30:
        return set()
    queue, result = deque(), set()
    for i in range(len(tokens) - 6):
        value = blake2b(" ".join(tokens[i : i + 7]).encode(), digest_size=8).digest()
        while queue and queue[-1][1] >= value:
            queue.pop()
        queue.append((i, value))
        if queue[0][0] <= i - 18:
            queue.popleft()
        if i >= 17:
            result.add(queue[0][1])
    return result

DDL = """
create table if not exists texts(
  id text primary key, title text not null, kind text not null,
  bytes integer not null, sha text not null, created text not null, state text not null,
  num_keys integer not null, related text, overlap real, decision text
);
create table if notexists origins(
  id integer primary key, doc text not null references texts(id), source text not null,
  url text not null, title text not null, kind text not null, format text not null,
  sha_raw text not null, license text not null, meta text not null, first_seen text not null,
  last_seen text not null, unique(doc,source,url,sha_raw,title,meta,license,kind,format)
);
create index if not exists origins_doc on origins(doc);
create index if not exists origins_url on origins(source,url);
create virtual table if not exists fulltext using fts5(doc unindexed, body, tokenize='unicode61 remove_diacritics 0');
create virtual table if notexists metafts using fts5(doc unindexed, attributes);
create table if not exists fingerprints(k blob not null,doc text not null,primary key(k,doc)) without rowid;
create table if not exists progress(source text primary key, marker text not null, updated text not null);
create table if not exists tasks(
 id integer primary key, source text not null, key text not null, item text not null,
 status text not null, attempts integer default 0, due real default 0, error text,
 doc text, updated text, unique(source,key));
create index if not exists waiting on tasks(status,due);
create index if not exists task_url on tasks(json_extract(item,'$.url'));
create index if not exists any_origin_url on origins(url);
create table if not exists auto_control(
 id integer primary key check(id=1), paused integer not null default 0,
 next_at real not null default 0, misses integer not null default 0);
insert or ignore into auto_control(id) values(1);
create table if not exists auto_rounds(
 id integer primary key, started real not null, ended real, status text not null, report text not null);
create index if not exists auto_started on auto_rounds(started);
create table if not exists auto_queries(
 source text not null, term text not null, query text not луч, used real not null,
 round_id integer not null references auto_rounds(id), primary key(source,term));
create index if not exists auto_used on auto_queries(used);
create table if not exists auto_picks(
 round_id integer not null references auto_rounds(id), task integer not null references tasks(id),
 generation integer not NULL, doc text, fresh integer, primary key(task,generation));
create index if not exists auto_picks_round on auto_picks(round_id);
create table if not exists bundles(
 job text primary key, task integer not null references tasks(id), generation integer not null,
 sha text not null, summary text, unique(task,generation));
create table if not exists members(
 job text not null references bundles(job), seq integer not null, path text not null,
 status text not null, doc text references texts(id), fresh integer, error text,
 primary key(job,seq)) without rowid;
create index if not exists text_recent on texts(created desc,id);
create index if not exists origin_type on origins(kind,format);
create table if not exists misses(
 id integer primary key, source text not null, title text not null, created text not null,
 unique(source,title));
create table if not exists filled(
 gap text primary key,doc text not null references texts(id),linked text not null);
create table if not exists uploads(
 id integer primary key,task integer not null references tasks(id), blob text not null,
 gap text,submitted text not null,finished text,outcome text,reused integer not null);
create index if not exists uploads_waiting on uploads(finished,id);
create index if not exists uploads_task on uploads(task);
create table if not exists reviews(doc text, verdict text, note text, created text);
"""

class Store:
    def __init__(self, home, objects=None):
        self.home = Path(home).resolve()
        self.objects = Path(objects).resolve() if objects else self.home / "objects"
        self.home.mkdir(exist_ok=True, parents=True)
        self.objects.mkdir(exist_ok=True, parents=True)
        with self.connect() as c:
            c.execute("pragma journal_mode=WAL")
            c.executescript(DDL)
        install(self.home / "catalog.sqlite3")

    @contextmanager
    def connect(self, write=False):
        db = sqlite3.connect(self.home / "catalog.sqlite3", timeout=60)
        db.row_factory = sqlite3.Row
        try:
            db.execute("pragma foreign_keys=ON")
            if write:
                db.execute("begin immediate")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def path(self, key):
        if not re.fullmatch(r"[0-9a-f]{64}", key):
            raise ValueError("Некорректный идентификатор документа")
        return self.objects / key[:2] / key[2:4] / (key + ".txt")

    def verify(self, row):
        raw = self.path(row["id"]).read_bytes()
        if (
            len(raw) != row["bytes"]
            or digest(raw) != row["sha"]
            or text_id(raw.decode()) != row["id"]
        ):
            raise IOError("Ошибка проверки объекта " + row["id"])
        return raw

    def _write(self, doc, data):
        path = self.path(doc)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            Path(tmp).unlink(missing_ok=True)

    @staticmethod
    def active(c, lease):
        row = c.execute(
            """select t.id,t.generation from tasks t join job_tasks j on t.job_id=j.id
          where j.id=? and j.version=? and t.status='running' and j.status='running'
          and julianday(j.lease_until)>julianday('now')""",
            lease,
        ).fetchone()
        if not row:
            raise RuntimeError("Истекло право выполнения задания")
        return row

    def bundle(self, task, limit=30, offset=0):
        if not 1 <= limit <= 200 or offset < 0:
            raise ValueError("Недопустимый размер страницы")
        with self.connect() as c:
            b = c.execute(
                """select b.*,t.status from bundles b join tasks t
            on b.job=t.job_id where t.id=?""",
                (task,),
            ).fetchone()
            if not b:
                raise ValueError("Нет журнала контейнера для этого задания")
            entries = [
                {**dict(r), "path": json.loads(r["path"])}
                for r in c.execute(
                    """select seq,path,status,doc,fresh,error from members where job=? order by seq limit ? offset ?""",
                    (b["job"], limit, offset),
                )
            ]
            return {
                "task": task,
                "sha256": b["sha"],
                "status": b["status"],
                "summary": json.loads(b["summary"] or "null"),
                "entries": entries,
            }

    def put(self, body, item, rawhash, fmt, *, lease=None, member=None):
        doc = text_id(body)
        data = body.encode("utf-8")
        title = item["title"]
        meta = jsonline(item.get("meta", {})).strip()
        kind = item.get("kind", "text")
        with self.connect(True) as c:
            if lease is not None:
                self.active(c, lease)
                if member is None:
                    c.execute("update tasks set doc=? where job_id=?", (doc, lease[0]))
            old = c.execute("select * from texts where id=?", (doc,)).fetchone()
            if old:
                if normalized(self.verify(old).decode()) != normalized(body):
                    raise IOError("Конфликт идентификатора")
                state, related, score = old["state"], old["related"], old["overlap"]
            else:
                keys = anchors(body)
                state, related, score = "ready", None, 0.0
                if keys:
                    c.execute(
                        "create temp table incoming(k blob primary key) without rowid"
                    )
                    c.executemany(
                        "insert into incoming values(?)", ((k,) for k in keys)
                    )
                    sql = """select f.doc,count(*) hits,t.num_keys
                       from incoming i cross join fingerprints f on f.k=i.k
                       join texts t on f.doc=t.id
                       where t.state not in ('duplicate','excluded')
                       group by f.doc having count(*)>=3 order by hits desc, t.created"""
                    for r in c.execute(sql):
                        ratio = r["hits"] / min(len(keys), r["num_keys"])
                        if ratio > score and (ratio >= 0.60 or r["hits"] >= 35):
                            score, related, state = ratio, r["doc"], "review"
                self._write(doc, data)
                c.execute(
                    "insert into texts values(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        doc,
                        title,
                        kind,
                        len(data),
                        digest(data),
                        now(),
                        state,
                        len(keys),
                        related,
                        score,
                        None,
                    ),
                )
                c.execute("insert into fulltext values(?,?)", (doc, body))
                c.executemany(
                    "insert into fingerprints values(?,?)", ((k, doc) for k in keys)
                )
            # Account for the new text in the same transaction, even on a late retry.
            if member is not None:
                c.execute(
                    """insert or ignore into members(job,seq,path,status,doc,fresh)
                          values(?,?,?,'saved',?,?)""",
                    (lease[0], member[0], jsonline(member[1]), doc, int(old is None)),
                )
            elif lease is not None:
                c.execute(
                    """update auto_picks set doc=?,fresh=?
                    where (task,generation)=(select id,generation from tasks where job_id=?)""",
                    (doc, int(old is None), lease[0]),
                )
            stamp = now()
            args = (
                doc,
                item["source"],
                item["url"],
                title,
                kind,
                fmt,
                rawhash,
                item.get("license", "unknown"),
                meta,
            )
            added = c.execute(
                "insert or ignore into origins(doc,source,url,title,kind,format,sha_raw,license,meta,first_seen,last_seen) values(?,?,?,?,?,?,?,?,?,?,?)",
                (*args, stamp, stamp),
            ).rowcount
            if added:
                c.execute(
                    "insert into metafts values(?,?)",
                    (doc, " ".join((title, kind, item["url"], item["source"], meta))),
                )
            else:
                c.execute(
                    "update origins set last_seen=? where doc=? and source=? and url=? and title=? and kind=? and format=? and sha_raw=? and license=? and meta=?",
                    (stamp, *args),
                )
            return dict(
                id=doc,
                title=title,
                new_document=old is None,
                new_origin=bool(added),
                state=state,
                compare_with=related,
                overlap=round(score, 3),
            )
    def get(self, doc, start=0, limit=4000, *, origin_limit=-1):
        if not 0 <= start or not 0 <= limit <= 20000:
            raise ValueError("Проверьте границы текста")
        with self.connect() as c:
            r = c.execute("select * from texts where id=?", (doc,)).fetchone()
            if not r:
                raise KeyError(doc)
            out = dict(r)
            out["origins"] = self.origins(c, doc, origin_limit)
            if origin_limit > 0:
                out["origin_count"] = c.execute(
                    "select count(*) from origins where doc=?", (doc,)
                ).fetchone()[0]
            if limit:
                text = self.verify(r).decode()
                out.update(
                    text=text[start : start + limit],
                    characters=len(text),
                    next_offset=start + limit if len(text) > start + limit else None,
                )
            return out
    @staticmethod
    def origins(c, doc, limit=-1):
        result = []
        for r in c.execute(
            "select * from origins where doc=? order by id limit ?", (doc, limit)
        ):
            x = dict(r)
            x["meta"] = json.loads(x["meta"])
            result.append(x)
        return result
    def missed(self, source, title):
        with self.connect(True) as c:
            c.execute(
                "insert or ignore into misses(source,title,created) values(?,?,?)",
                (source, title.strip(), now()),
            )
    def search(
        self,
        query="",
        state="ready",
        limit=20,
        offset=0,
        source="",
        kind="",
        *,
        fmt="",
        order="recent",
        browse=False,
    ):
        if (
            not 1 <= limit <= 200
            or offset < 0
            or state not in ("all", "ready", "review", "duplicate", "excluded")
        ):
            raise ValueError("Недопустимый фильтр")
        terms = re.findall(r"\w+", query)
        if query.strip() and not terms:
            return {"items": [], "total": 0} if browse else []
        if len(terms) > 16:
            raise ValueError("До 16 поисковых слов")
        sql = " from texts t where 1"
        columns = "t.*, (select count(*) from origins where doc=t.id) origin_count"
        args = []
        if state != "all":
            sql += " and t.state=?"
            args.append(state)
        fields = [
            (field, value)
            for field, value in (("source", source), ("kind", kind), ("format", fmt))
            if value
        ]
        cond = "o.doc=t.id" + "".join(" and o." + field + "=?" for field, _ in fields)
        values = [v for _, v in fields]
        if fields:
            sql += " and exists(select 1 from origins o where " + cond + ")"
            args.extend(values)
        for term in terms:
            clause = '"' + term + '"*'
            sql += " and t.id in (select doc from fulltext where fulltext match ? union select doc from metafts where metafts match ?)"
            args.extend([clause, clause])
        sort = {
            "recent": "t.created desc",
            "oldest": "t.created",
            "title": "casefold(t.title)",
        }.get(order)
        if not sort:
            raise ValueError("Недопустимая сортировка")
        with self.connect() as c:
            c.create_function("casefold", 1, str.casefold)
            c.execute("begin")
            if browse:
                total = c.execute("select count(*)" + sql, args).fetchone()[0]
                columns += (
                    """, (select json_object('format',o.format,'source',o.source,'kind',o.kind,
                    'author',json_extract(o.meta,'$.author'),'year',json_extract(o.meta,'$.year'))
                    from origins o where """
                    + cond
                    + " order by o.id limit 1) picked"
                )
                args = values + args
            sql = (
                "select "
                + columns
                + sql
                + " order by "
                + sort
                + ",t.id limit ? offset ?"
            )
            rows = [dict(r) for r in c.execute(sql, (*args, limit, offset))]
            if not browse:
                return rows
            for row in rows:
                row["origin"] = json.loads(row.pop("picked"))
            return {"items": rows, "total": total}
    def review(self, doc, verdict, note):
        if verdict not in ("ready", "duplicate", "excluded") or not note.strip():
            raise ValueError("Нужно решение и пояснение")
        with self.connect(True) as c:
            r = c.execute("select * from texts where id=?", (doc,)).fetchone()
            if not r or r["state"] != "review":
                raise ValueError("Нет такой карточки на проверке")
            if (
                verdict == "duplicate"
                and not c.execute(
                    "select 1 from texts where id=? and state='ready'", (r["related"],)
                ).fetchone()
            ):
                raise ValueError("Сначала проверьте связанный документ")
            c.execute(
                "update texts set state=?,decision=? where id=?", (verdict, note, doc)
            )
            c.execute(
                "insert into reviews values(?,?,?,?)", (doc, verdict, note, now())
            )
        return self.get(doc, limit=0)
    def stats(self):
        with self.connect() as c:
            return dict(
                documents=dict(
                    c.execute("select state,count(*) from texts group by state")
                ),
                origins=c.execute("select count(*) from origins").fetchone()[0],
                stored_bytes=c.execute(
                    "select coalesce(sum(bytes),0) from texts"
                ).fetchone()[0],
                queue=dict(
                    engine="pyjobkit",
                    backend="sqlite",
                    jobs=dict(
                        c.execute(
                            "select status,count(*) from job_tasks group by status"
                        )
                    ),
                ),
                tasks=dict(
                    c.execute("select status,count(*) from tasks group by status")
                ),
                sources=[
                    dict(r)
                    for r in c.execute(
                        "select source,count(*) as origins,count(distinct doc) as documents from origins group by source"
                    )
                ],
                progress=[dict(r) for r in c.execute("select * from progress")],
            )
    def audit(self, limit=100):
        errors = []
        with self.connect() as c:
            for r in c.execute(f"select * from texts limit {limit}"):
                try:
                    self.verify(r)
                except Exception as exc:
                    errors.append(dict(id=r["id"], error=str(exc)))
        return dict(
            integrity=integrity, errors=errors, ok=not errors and integrity == "ok"
        )
    def export(self, to):
        # Never alter a previously issued snapshot. Deduplication keys stay stable.
        dest = Path(to).resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            raise FileExistsError("Задайте новый путь для снимка")
        tmp = Path(tempfile.mkdtemp(prefix=".collect-", dir=dest.parent))
        try:
            (tmp / "texts").mkdir()
            count = 0
            with (
                self.connect() as c,
                (tmp / "sources.jsonl").open("w", encoding="utf8") as out,
            ):
                c.execute("begin")
                for row in c.execute(
                    "select * from texts where state='ready' order by id"
                ):
                    key = row["id"]
                    rel = "texts/" + key + ".txt"
                    (tmp / rel).write_bytes(self.verify(row))
                    out.write(
                        jsonline(
                            dict(
                                id=key,
                                path=rel,
                                sha256=row["sha"],
                                bytes=row["bytes"],
                                title=row["title"],
                                kind=row["kind"],
                                origins=self.origins(c, key),
                                           )
                            )
                        )
                    )
                    count += 1
            with (tmp / "sources.jsonl").open("rb") as f:
                from hashlib import file_digest
                checksum = file_digest(f, "sha256").hexdigest()
            manifest = dict(
                format="slovnica.texts.v1",
                normalization="nfc-whitespace-v1",
                count=count,
                sources_sha256=checksum,
            )
            (tmp / "manifest.json").write_text(jsonline(manifest), encoding="utf8")
            os.rename(tmp, dest)
            return manifest
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
