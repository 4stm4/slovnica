import argparse
import json
import sys
import time

from .collector import Collector


def main():
    parser = argparse.ArgumentParser("slovnica")
    cmds = parser.add_subparsers(dest="cmd", required=True)
    web = cmds.add_parser("web", help="Открыть локальный веб-интерфейс")
    web.add_argument("--port", type=int, default=8770)
    for cmd in ["stats", "audit", "mcp", "serve"]:
        cmds.add_parser(cmd)
    for cmd in ["sync", "search", "online", "worker"]:
        child = cmds.add_parser(cmd)
        if cmd in ("search", "online"):
            child.add_argument("query", nargs="?", default="")
        if cmd == "online":
            child.add_argument("--source", default="wikisource")
        if cmd == "search":
            child.add_argument("--state", default="ready")
        if cmd == "sync":
            child.add_argument("source")
            child.add_argument("--refresh", action="store_true")
        if cmd == "worker":
            child.add_argument("--sleep", type=int, default=15)
            child.add_argument("--once", action="store_true")
        child.add_argument("--limit", type=int, default=3 if cmd == "online" else 10)
    auto = cmds.add_parser("auto", help="Автономный поиск пробелов и сбор текстов")
    auto.add_argument(
        "--once", action="store_true", help="Выполнить один доступный шаг"
    )
    cmds.add_parser("auto-status").add_argument("--limit", type=int, default=5)
    cmds.add_parser("auto-pause")
    cmds.add_parser("auto-resume")
    cmds.add_parser("model-check")
    ask = cmds.add_parser(
        "ask", help="Найти и скачать тексты по заданию для локальной модели"
    )
    ask.add_argument("task")
    ask.add_argument("--limit", type=int, default=3)
    ask.add_argument(
        "--source",
        action="append",
        help="Разрешённый источник. Можно указать несколько раз.",
    )
    ask.add_argument(
        "--preview", action="store_true", help="Только подбор, без загрузки текстов"
    )
    imp = cmds.add_parser("import", help="Локальный файл, .torrent или magnet")
    imp.add_argument("path")
    imp.add_argument("--refresh", action="store_true")
    imp.add_argument("--charset", default="")
    fetch = cmds.add_parser("fetch", help="Зарегистрированный источник и адрес")
    fetch.add_argument("source")
    fetch.add_argument("url")
    fetch.add_argument("--title", default="")
    fetch.add_argument("--format", default="auto")
    fetch.add_argument("--refresh", action="store_true")
    bundle = cmds.add_parser("bundle", help="Результаты разбора архива или раздачи")
    bundle.add_argument("task", type=int)
    bundle.add_argument("--limit", type=int, default=30)
    bundle.add_argument("--offset", type=int, default=0)
    get = cmds.add_parser("get")
    get.add_argument("id")
    get.add_argument("--offset", type=int, default=0)
    cmds.add_parser("export").add_argument("dest")
    cmds.add_parser("retry").add_argument("task", type=int)
    jobs = cmds.add_parser("jobs")
    jobs.add_argument("--status", default="")
    decide = cmds.add_parser("review")
    decide.add_argument("id")
    decide.add_argument("verdict", choices=["ready", "duplicate", "excluded"])
    decide.add_argument("note")
    a = parser.parse_args()
    if a.cmd == "web":
        from .web import run

        return run(a.port)
    if a.cmd in ("serve", "mcp"):
        from .server import server

        server.run(transport="stdio" if a.cmd == "mcp" else "streamable-http")
        return
    if a.cmd in ("model-check", "ask"):
        from .model import ModelError, check, collect

        try:
            result = (
                check()
                if a.cmd == "model-check"
                else collect(
                    Collector.configured(), a.task, a.limit, a.source, a.preview
                )
            )
        except (ModelError, ValueError, OSError) as exc:
            print(
                json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False),
                file=sys.stderr,
            )
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if result.get("errors") or any(
            r["status"] in ("failed", "invalid", "retry")
            for r in result.get("results", [])
        ):
            return 2
        return 0
    service = Collector.configured()
    s = service.store
    if a.cmd in {"auto", "auto-status", "auto-pause", "auto-resume"}:
        from .autonomy import Autonomous

        agent = Autonomous(service)
        if a.cmd != "auto":
            info = (
                agent.status(a.limit)
                if a.cmd == "auto-status"
                else agent.pause(a.cmd == "auto-pause")
            )
            print(json.dumps(info, ensure_ascii=False, indent=2))
            return 0
        if a.once:
            info = agent.step()
            print(json.dumps(info, ensure_ascii=False))
            return (
                2
                if info["status"] in {"error", "search_error", "no_sources", "partial"}
                else 0
            )
        with agent.daemon() as acquired:
            if not acquired:
                print(
                    "Автономный процесс уже запущен для этого каталога.",
                    file=sys.stderr,
                )
                return 2
            previous = None
            while True:
                info = agent.step()
                if info != previous:
                    print(json.dumps(info, ensure_ascii=False), flush=True)
                    previous = info
                time.sleep(15)
    if a.cmd == "worker":
        return run_worker(service, a.limit, a.sleep, a.once)
    result = {
        "import": lambda: service.local(a.path, a.refresh, a.charset),
        "fetch": lambda: service.fetch(
            a.source, a.url, a.title or a.url, a.format, refresh=a.refresh
        ),
        "bundle": lambda: s.bundle(a.task, a.limit, a.offset),
        "stats": s.stats,
        "audit": s.audit,
        "get": lambda: s.get(a.id, a.offset),
        "sync": lambda: service.sync(a.source, a.limit, a.refresh),
        "search": lambda: s.search(a.query, a.state, a.limit),
        "online": lambda: service.online(a.source, a.query, a.limit),
        "review": lambda: s.review(a.id, a.verdict, a.note),
        "export": lambda: s.export(a.dest),
        "retry": lambda: service.retry(a.task),
        "jobs": lambda: service.jobs(status=a.status),
    }[a.cmd]()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if a.cmd in ("import", "fetch") and result["status"] != "done":
        return 2
    if a.cmd == "audit" and not result["ok"]:
        return 1
    if a.cmd in ("sync", "online") and any(
        row["status"] in ("failed", "invalid", "retry")
        for row in (result if a.cmd == "online" else result["results"])
    ):
        return 2


def run_worker(service, limit, pause, once=False):
    if not 1 <= limit <= 100 or pause < 1:
        raise ValueError("Проверьте limit и sleep")
    while True:
        errors = False
        for name, src in service.sources.items():
            try:
                # A disabled listing may still have explicit MCP requests to finish.
                if not src.get("enabled"):
                    ids = service.pending_ids(name, limit)
                    if not ids:
                        continue
                    info = dict(source=name, results=service.work_many(ids))
                else:
                    info = service.sync(name, limit)
                errors |= any(
                    r["status"] in ("failed", "retry", "invalid")
                    for r in info["results"]
                )
                if info["results"]:
                    print(json.dumps(info, ensure_ascii=False), flush=True)
                elif info.get("end_of_listing") and src.get("rescan_seconds"):
                    with service.store.connect() as c:
                        due = c.execute(
                            "select unixepoch()-unixepoch(updated) from progress where source=?",
                            (name,),
                        ).fetchone()
                    if due and due[0] >= max(300, int(src["rescan_seconds"])):
                        report = service.sync(name, limit, True)
                        errors |= any(
                            r["status"] in ("failed", "retry", "invalid")
                            for r in report["results"]
                        )
                        print(json.dumps(report, ensure_ascii=False), flush=True)
            except Exception as err:
                errors = True
                print(
                    json.dumps({"source": name, "error": str(err)}, ensure_ascii=False),
                    flush=True,
                    file=sys.stderr,
                )
        if once:
            return 2 if errors else 0
        time.sleep(pause)


if __name__ == "__main__":
    sys.exit(main())
