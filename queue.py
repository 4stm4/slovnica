"""One durable PyJobKit queue shared by CLI, MCP and the background scanner."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from uuid import UUID

from pyjobkit import Engine, Worker
from pyjobkit.backends.sql import SQLBackend
from pyjobkit.backends.sql.schema import JobTasks, metadata
from pyjobkit.retry import ExponentialBackoff
from sqlalchemy import URL, create_engine, update
from sqlalchemy.ext.asyncio import create_async_engine

KIND = "slovnica.download"
LEASE = 90
ATTEMPTS = 4

# The listing cursor and the unsubmitted items live in the same transaction.
# Binding the queue id at INSERT time also survives a crash after enqueue_many.
# The second trigger is a read model, not another retry scheduler.
TRIGGERS = [
    """
    CREATE TRIGGER IF NOT EXISTS bind_download AFTER INSERT ON job_tasks
    WHEN new.kind = 'slovnica.download'
    BEGIN
        UPDATE tasks SET job_id=new.id
        WHERE id=json_extract(new.payload,'$.task')
          AND generation=json_extract(new.payload,'$.generation') AND job_id IS NULL;
        SELECT CASE WHEN changes()<>1 THEN RAISE(ABORT,'unknown download') END;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS reflect_download
    AFTER UPDATE OF status,leased_by,lease_until,scheduled_for,attempts ON job_tasks
    WHEN new.kind = 'slovnica.download'
    BEGIN
        UPDATE tasks SET
            status=CASE
              WHEN new.status='success' THEN 'done'
              WHEN new.status IN ('failed','cancelled','timeout') THEN 'failed'
              WHEN new.leased_by IS NOT NULL THEN 'running'
              WHEN new.attempts>0 THEN 'retry' ELSE 'queued' END,
            due=CASE
              WHEN new.leased_by IS NOT NULL THEN (julianday(new.lease_until)-2440587.5)*86400
              WHEN new.status='queued' THEN (julianday(new.scheduled_for)-2440587.5)*86400
              ELSE 0 END,
            attempts=new.attempts+coalesce(json_extract(new.payload,'$.previous'),0),
            error=CASE WHEN new.status='success' THEN NULL
                       ELSE coalesce(json_extract(new.result,'$.error'),error) END,
            updated=strftime('%Y-%m-%dT%H:%M:%fZ','now')
        WHERE job_id=new.id;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS supersede_download AFTER UPDATE OF generation ON tasks
    WHEN old.job_id IS NOT NULL AND old.generation<>new.generation
    BEGIN
        UPDATE job_tasks SET status='cancelled',cancel_requested=1,finished_at=CURRENT_TIMESTAMP,
               version=version+1 WHERE id=old.job_id AND status='queued' AND leased_by IS NULL;
    END
    """,
]


def install(path):
    """Bootstrap the library schema and upgrade 0.1.0 in a single write transaction."""
    if sqlite3.sqlite_version_info < (3, 38):
        raise RuntimeError("Нужен SQLite 3.38+ с FTS5 и JSON")
    db = create_engine(
        URL.create("sqlite", database=str(path)), connect_args={"timeout": 60}
    )
    try:
        with db.begin() as conn:
            sql = conn.exec_driver_sql
            sql("BEGIN IMMEDIATE")
            metadata.create_all(conn)
            columns = {r[1] for r in sql("PRAGMA table_info(tasks)")}
            if "generation" not in columns:
                sql(
                    "ALTER TABLE tasks ADD COLUMN generation INTEGER NOT NULL DEFAULT 0"
                )
            if "job_id" not in columns:
                sql("ALTER TABLE tasks ADD COLUMN job_id TEXT")
                # 0.1 kept the old document on a pending refresh.
                sql(
                    "UPDATE tasks SET doc=NULL WHERE status IN ('queued','running','retry')"
                )
            sql("CREATE UNIQUE INDEX IF NOT EXISTS task_job ON tasks(job_id)")
            for trigger in TRIGGERS:
                sql(trigger)
    finally:
        db.dispose()


class ScopedBackend(SQLBackend):
    """Restrict a once-drain to one requested job. SQLite 3.38+ has UPDATE RETURNING."""

    target = None
    version = None

    async def claim_batch(self, worker_id, *, limit=1):
        if self.target is None or limit < 1:
            return []
        # Compare and claim in a single statement, even across different processes.
        # Use the same datetime precision as SQLBackend.enqueue on SQLite.
        c = JobTasks.c
        now = datetime.now(UTC)
        stmt = (
            update(JobTasks)
            .where(
                c.id == self.target,
                c.kind == KIND,
                c.status == "queued",
                c.scheduled_for <= now,
                c.leased_by.is_(None),
            )
            .values(
                leased_by=str(worker_id),
                lease_until=now + timedelta(seconds=self.lease_ttl_s),
                version=c.version + 1,
            )
            .returning(*JobTasks.c)
        )
        async with self.engine.begin() as conn:
            row = (await conn.execute(stmt)).mappings().first()
        self.target = None
        if not row:
            return []
        self.version = row["version"]
        return [{**row, "id": UUID(row["id"])}]

    async def succeed(self, job_id, result, *, expected_version=None):
        # The executor returns a rejection for invalid input. Do not retry it.
        if "error" in result:
            return await self.fail(job_id, result, expected_version=expected_version)
        await super().succeed(job_id, result, expected_version=expected_version)


class Download:
    kind = KIND

    def __init__(self, catalog, backend):
        self.catalog = catalog
        self.backend = backend
        self.results = {}

    async def run(self, *, job_id, payload, ctx):
        task = payload["task"]
        lease = (str(job_id), self.backend.version)
        try:
            result = await asyncio.to_thread(self.catalog.download, task, lease)
        except Exception as exc:
            reason = (type(exc).__name__ + ": " + str(exc))[:360]
            if isinstance(exc, (ValueError, KeyError, TypeError)) or getattr(
                exc, "code", None
            ) in (400, 401, 403, 404, 410):
                return {"error": reason}
            with self.catalog.store.connect(True) as c:
                c.execute(
                    """UPDATE tasks SET error=? WHERE job_id=? AND EXISTS
                    (SELECT 1 FROM job_tasks WHERE id=tasks.job_id AND version=?)""",
                    (reason, *lease),
                )
            raise RuntimeError(reason) from exc
        self.results[str(job_id)] = result
        return {"id": result["id"]}


def task_row(store, task):
    with store.connect() as c:
        row = c.execute("SELECT * FROM tasks WHERE id=?", (task,)).fetchone()
    if not row:
        raise KeyError(task)
    return row


def pending(row):
    return row["status"] in ("queued", "running", "retry") and row["due"] <= time.time()


def report(row, results, store=None):
    item = json.loads(row["item"])
    job = row["job_id"]
    data = {
        "task": row["id"],
        "job_id": job,
        "attempts": row["attempts"],
        "status": row["status"],
        "id": row["doc"],
        "title": item.get("title"),
        "url": item.get("url"),
        "error": row["error"] or item.get("reason"),
    }
    if row["status"] == "done":
        data.update(results.get(job, {}))
        if store and not data.get("id") and job not in results:
            with store.connect() as db:
                r = db.execute(
                    "select summary from bundles where job=?", (job,)
                ).fetchone()
                if r and r[0]:
                    data["bundle"] = json.loads(r[0])
    if row["status"] == "retry":
        data["due"] = row["due"]
    return data


async def process(catalog, ids):
    """Serial per batch for a small host. Each worker may only claim its own UUID."""
    store = catalog.store
    rows = [task_row(store, t) for t in ids]
    due = [r for r in rows if pending(r)]
    if not due:
        return [report(r, {}, store) for r in rows]
    catalog.check_capacity()
    db = create_async_engine(
        URL.create("sqlite+aiosqlite", database=str(store.home / "catalog.sqlite3")),
        connect_args={"timeout": 60},
    )
    backend = ScopedBackend(db, prefer_pg_skip_locked=False, lease_ttl_s=LEASE)
    executor = Download(catalog, backend)
    try:
        async with Engine(backend=backend, executors=[executor]) as engine:
            specs = [
                {
                    "kind": KIND,
                    "payload": {
                        "task": r["id"],
                        "generation": r["generation"],
                        "previous": r["attempts"],
                    },
                    "idempotency_key": f"{KIND}:{r['id']}:{r['generation']}",
                    "max_attempts": max(1, ATTEMPTS - r["attempts"]),
                    "timeout_s": int(os.getenv("SLOVNICA_JOB_SECONDS", "21600")),
                }
                for r in due
                if not r["job_id"]
            ]
            if specs:
                await engine.enqueue_many(specs)
            for old in due:
                row = task_row(store, old["id"])
                if row["generation"] != old["generation"] or not pending(row):
                    continue
                catalog.check_capacity()
                backend.target = row["job_id"]
                worker = Worker(
                    engine,
                    max_concurrency=1,
                    batch=1,
                    lease_ttl=LEASE,
                    stop_timeout=None,
                    retry_policy=ExponentialBackoff(base=120, max_delay_s=480),
                )
                await worker.run(once=True)
    finally:
        await db.dispose()
    return [report(task_row(store, t), executor.results, store) for t in ids]
