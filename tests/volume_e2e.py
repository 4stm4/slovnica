"""Synthetic 100k small texts. A scaling check, not a benchmark of full novels."""

import argparse
from pathlib import Path
import tempfile
import time
from zipfile import ZipFile
from slovnica.collector import Collector
from slovnica.store import Store


def check(count, unique):
    with tempfile.TemporaryDirectory() as directory:
        folder = Path(directory)
        archive = folder / "books.zip"
        with ZipFile(archive, "w", allowZip64=True) as stream:
            for i in range(count):
                stream.writestr(
                    f"{i:06}.txt",
                    f"Короткая тестовая история под номером {i % unique}. Слова для проверки дедупликации.",
                )
        cat = Collector(Store(folder / "data"), {})
        print("ZIP bytes", archive.stat().st_size, flush=True)
        start = time.monotonic()
        result = cat.local(str(archive))
        print("import seconds", round(time.monotonic() - start, 2), result, flush=True)
        assert result["status"] == "done" and result["new_documents"] == unique
        assert result["bundle"]["duplicates"] == count - unique
        assert cat.store.stats()["origins"] == count and cat.store.audit()["ok"]
        batch = cat.store.export(folder / "batch")
        assert batch["count"] == unique
        assert cat.store.bundle(result["task"], 1, count - 1)["entries"][0]["doc"]
        print("AUDIT + EXPORT OK", batch)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=100000)
    parser.add_argument("--unique", type=int, default=1000)
    args = parser.parse_args()
    check(args.count, args.unique)
