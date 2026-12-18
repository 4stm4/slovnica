"""Same-origin catalog UI, separate from MCP and the autonomous process."""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import anyio
import uvicorn
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from . import desk
from .bundles import space
from .collector import Collector

STATIC = Path(__file__).parent / "static"
log = logging.getLogger("slovnica.web")


def problem(message, status=400):
    return JSONResponse({"error": message}, status_code=status)


def integer(raw, start, end):
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ValueError("Неверное число") from None
    if not start <= value <= end:
        raise ValueError("Недопустимый размер страницы")
    return value


def options():
    origin = os.environ.get("SLOVNICA_WEB_ORIGIN", "").rstrip("/")
    password = os.environ.get("SLOVNICA_WEB_PASSWORD", "")
    if origin:
        u = urlsplit(origin)
        if (
            not password
            or u.scheme not in ("http", "https")
            or not u.hostname
            or u.username
            or u.query
            or u.fragment
            or u.path
        ):
            raise ValueError(
                "Для сетевого доступа укажите адрес с протоколом без пути и SLOVNICA_WEB_PASSWORD"
            )
    return origin, password


def create_app(catalog=None):
    origin, password = options()
    cat = catalog or Collector.configured()
    store = cat.store
    inbox = desk.Inbox(cat)
    wakeup = asyncio.Event()
    stopping = asyncio.Event()
    writing = asyncio.Semaphore(2)

    async def process():
        while not stopping.is_set():
            wakeup.clear()
            try:
                if await asyncio.to_thread(inbox.work_one):
                    continue
            except Exception:
                log.exception("Не удалось обработать файл. Задание сохранено.")
            try:
                await asyncio.wait_for(wakeup.wait(), timeout=3)
            except TimeoutError:
                pass

    @asynccontextmanager
    async def lifespan(app):
        task = asyncio.create_task(process())
        try:
            yield
        finally:
            stopping.set()
            wakeup.set()
            await task

    def static(request):
        return FileResponse(STATIC / (request.url.path[1:] or "index.html"))

    def listing(request):
        params = request.query_params
        tab = request.path_params["tab"]
        q = params.get("q", "").strip()
        if len(q) > 300:
            raise ValueError("Сократите запрос до 300 символов")
        limit = integer(params.get("limit", 20), 1, 100)
        offset = integer(params.get("offset", 0), 0, 2**40)
        if tab == "summary":
            data = desk.summary(store)
        elif tab == "catalog":
            data = store.search(
                q,
                params.get("state") or "all",
                limit,
                offset,
                params.get("source", ""),
                params.get("kind", ""),
                fmt=params.get("fmt", ""),
                order=params.get("order", "recent"),
                browse=True,
            )
        elif tab == "missing":
            data = desk.gaps(store, q, params.get("resolved") == "1", limit, offset)
        elif tab == "uploads":
            data = desk.history(store, q, params.get("state", ""), limit, offset)
        else:
            return problem("Не найдено", 404)
        return JSONResponse(data)

    def doc(request):
        key = request.path_params["doc"]
        offset = integer(request.query_params.get("offset", 0), 0, 2**40)
        if request.url.path.endswith("/download"):
            with store.connect() as db:
                row = db.execute("select * from texts where id=?", (key,)).fetchone()
                if not row:
                    raise KeyError(key)
                store.verify(row)
            return FileResponse(
                store.path(key),
                filename="slovnica-" + key[:16] + ".txt",
                media_type="text/plain",
            )
        # Limit the origin list even for texts occurring in a very large archive.
        result = store.get(key, offset, 8000, origin_limit=25)
        return JSONResponse(result)

    def members(request):
        n = integer(request.path_params["task"], 1, 2**40)
        offset = integer(request.query_params.get("offset", 0), 0, 2**40)
        return JSONResponse(store.bundle(n, 30, offset))

    def connect(request):
        gap = request.path_params["gap"]
        doc = request.path_params.get("doc")
        with store.connect(True) as db:
            desk.link(db, gap, doc)
        return JSONResponse({"ok": True})

    async def upload(request):
        raw = request.headers.get("x-upload-meta", "")
        if not raw or len(raw) > 7500:
            return problem("Проверьте описание файла")
        try:
            data = json.loads(unquote(raw))
        except (ValueError, RecursionError):
            return problem("Не удалось прочитать описание")
        item, gap, limit = desk.check_metadata(data)
        if int(request.headers.get("content-length", "0")) > limit:
            return problem("Файл превышает лимит", 413)
        path = inbox.root / uuid4().hex
        accepted = False
        async with writing:
            try:
                sha = hashlib.sha256()
                size = 0
                async with await anyio.open_file(path, "xb") as f:
                    async for part in request.stream():
                        if not part:
                            continue
                        size += len(part)
                        if size > limit:
                            return problem("Файл превышает лимит", 413)
                        await run_in_threadpool(space, inbox.root, len(part))
                        sha.update(part)
                        await f.write(part)
                    if not size:
                        return problem("Файл пуст")
                    await f.flush()
                    await run_in_threadpool(os.fsync, f.fileno())
                receipt = await run_in_threadpool(
                    inbox.enqueue, path, sha.hexdigest(), item, gap
                )
                accepted = True
                wakeup.set()
                return JSONResponse(receipt, status_code=202)
            finally:
                if not accepted:
                    path.unlink(missing_ok=True)

    async def invalid(request, exception):
        return problem(str(exception))

    async def not_found(request, exception):
        return problem("Текст не найден", 404)

    async def io_error(request, exception):
        log.error("Ошибка ввода-вывода: %s", exception)
        return problem("Проверьте хранилище и свободное место", 507)

    app = Starlette(
        routes=[
            *[Route(p, static) for p in ("/", "/app.css", "/app.js")],
            Route("/api/upload", upload, methods=["POST"]),
            Route("/api/missing/{gap}/link/{doc}", connect, methods=["POST"]),
            Route("/api/missing/{gap}/link", connect, methods=["DELETE"]),
            Route("/api/text/{doc}", doc),
            Route("/api/text/{doc}/download", doc),
            Route("/api/bundle/{task}", members),
            Route("/api/{tab}", listing),
        ],
        lifespan=lifespan,
        exception_handlers={
            ValueError: invalid,
            KeyError: not_found,
            OSError: io_error,
        },
    )

    async def guard(request, call_next):
        host = request.headers.get("host", "")
        try:
            netloc = urlsplit("//" + host)
            local = (
                netloc.hostname in ("localhost", "127.0.0.1", "::1")
                and not netloc.username
                and not netloc.path
            )
        except ValueError:
            local = False
        if not local and not (origin and host == urlsplit(origin).netloc):
            return problem("Хост не разрешён", 403)
        if password:
            token = (
                "Basic " + base64.b64encode(("slovnica:" + password).encode()).decode()
            )
            if not hmac.compare_digest(
                request.headers.get("authorization", "").encode(), token.encode()
            ):
                return Response(
                    status_code=401,
                    headers={
                        "WWW-Authenticate": 'Basic realm="Slovnica", charset="UTF-8"'
                    },
                )
        if request.method not in {"GET", "HEAD"}:
            sent = request.headers.get("origin")
            if request.headers.get("x-slovnica") != "1" or (
                sent
                and sent != (origin if not local else request.url.scheme + "://" + host)
            ):
                return problem("Откройте форму в самом каталоге", 403)
        result = await call_next(request)
        result.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
                "Referrer-Policy": "no-referrer",
            }
        )
        return result

    app.add_middleware(BaseHTTPMiddleware, dispatch=guard)
    return app


def run(port):
    origin, _ = options()
    host = (
        "0.0.0.0"
        if origin or os.environ.get("SLOVNICA_WEB_CONTAINER") == "1"
        else "127.0.0.1"
    )
    uvicorn.run(
        create_app(), host=host, port=port, proxy_headers=False, access_log=False
    )
