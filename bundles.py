"""Bounded container traversal. An entry name is metadata, never a write path."""

from __future__ import annotations
import hashlib
import os
import plistlib
import posixpath
import re
import shutil
import tempfile
import zipfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit
from lxml.etree import LxmlError
from .formats import SUFFIXES, MIME, digest, extract, html_text, plain, xml
from .store import jsonline

MIB = 1024**2
FILTERS = {
    "gz": "gzip",
    "bz2": "bzip2",
    "xz": "xz",
    "zst": "zstd",
    "tgz": "gzip",
    "tbz": "bzip2",
    "tbz2": "bzip2",
    "txz": "xz",
    "tzst": "zstd",
}


class Limit(ValueError):
    """Stop at a hard budget, even inside a nested container."""


def positive(key, default):
    n = int(os.getenv("SLOVNICA_" + key, default))
    if n < 1:
        raise ValueError(key + " должен быть положительным")
    return n


def maximum():
    return positive("ARCHIVE_MIB", 4096) * MIB


def filename(url):
    return unquote(urlsplit(url).path.rsplit("/", 1)[-1]) or "download"


def kind(name):
    return SUFFIXES.get(PurePosixPath(name).suffix.lower())


def safe(name):
    return (
        isinstance(name, str)
        and 0 < len(name) <= 2048
        and (
            not name.startswith(("/", "\\"))
            and "\\" not in name
            and not re.match(r"^[A-Za-z]:", name)
            and ".." not in name.split("/")
            and not any(ord(ch) < 32 for ch in name)
        )
    )


def hashfile(path, algorithm="sha256"):
    with path.open("rb") as f:
        return hashlib.file_digest(f, algorithm).hexdigest()


def space(path, needed):
    if (
        shutil.disk_usage(path).free
        < needed + int(os.getenv("SLOVNICA_RESERVE_MIB", "256")) * MIB
    ):
        raise OSError("Недостаточно свободного места для временных файлов")


def chunks(file):
    while block := file.read(128 * 1024):
        yield block


def epub(path, budget):
    # The package's spine defines reading order. No referenced URL is fetched.
    with zipfile.ZipFile(path) as z:
        if len(z.filelist) > budget.max_files:
            raise Limit("Слишком много частей EPUB")
        remaining = budget.text_limit
        names = set()
        for part in z.filelist:
            if not safe(part.filename) or part.filename in names:
                raise ValueError("Неоднозначный путь EPUB")
            names.add(part.filename)

        def read(name):
            nonlocal remaining
            if not safe(name) or name not in names:
                raise ValueError("Нет части EPUB")
            info = z.getinfo(name)
            if info.flag_bits & 1 or info.file_size > remaining:
                raise ValueError("Часть EPUB зашифрована или велика")
            with z.open(info) as f:
                data = f.read(remaining + 1)
            remaining -= len(data)
            budget.consume(len(data))
            if remaining < 0:
                raise Limit("Превышен размер книги EPUB")
            return data

        opf = xml(read("META-INF/container.xml")).xpath(
            '//*[local-name()="rootfile"]/@full-path'
        )
        if not opf:
            raise ValueError("Отсутствует OPF")
        package = xml(read(opf[0]))
        book_title = package.xpath(
            '//*[local-name()="metadata"]/*[local-name()="title"]/text()'
        )
        manifest = {
            obj.get("id"): obj
            for obj in package.xpath(
                '//*[local-name()="manifest"]/*[local-name()="item"]'
            )
        }
        parts = []
        for ref in package.xpath('//*[local-name()="spine"]/*[local-name()="itemref"]'):
            if ref.get("linear") == "no":
                continue
            item = manifest.get(ref.get("idref"))
            if item is None and ref.get("idref") == "cover":
                # Some Internet Archive exports refer to a cover absent from the manifest.
                budget.details["missing_covers"] = (
                    budget.details.get("missing_covers", 0) + 1
                )
                continue
            if item is None:
                raise ValueError("Неверная ссылка spine")
            if "nav" in item.get("properties", "").split():
                continue
            if item.get("media-type") not in ("text/html", "application/xhtml+xml"):
                continue
            link = urlsplit(item.get("href", ""))
            if link.scheme or link.netloc:
                raise ValueError("Внешняя глава EPUB")
            name = posixpath.normpath(
                posixpath.join(posixpath.dirname(opf[0]), unquote(link.path))
            )
            data = re.sub(r"^\s*<\?xml[^>]*\?>", "", plain(read(name)))
            if data.strip():
                parts.append(html_text(data, False))
        body = "\n\n".join(p for p in parts if p)
        extract(body.encode(), "book.txt", "text/plain")
        return body, (str(book_title[0]).strip()[:500] if book_title else "")


class Bundle:
    def __init__(self, catalog, item, lease, folder):
        self.catalog = catalog
        self.store = catalog.store
        self.lease = lease
        self.job = lease[0]
        self.item = item
        self.folder = folder
        self.max_files = positive("MEMBERS", 150000)
        self.max_depth = positive("DEPTH", 5)
        self.text_limit = positive("TEXT_MIB", 16) * MIB
        self.max_bytes = positive("EXPANDED_MIB", 16384) * MIB
        self.total = 0
        self.seq = 0
        self.skipped = 0
        self.details = {}
        self.resume_until = 0

    def consume(self, n):
        self.total += n
        if self.total > self.max_bytes:
            raise Limit("Превышен общий лимит распаковки")

    def next(self):
        self.seq += 1
        if self.seq > self.max_files:
            raise Limit("Превышен лимит числа элементов")
        if self.seq % 100 == 0:
            with self.store.connect() as db:
                self.store.active(db, self.lease)
            self.catalog.check_capacity()
        return self.seq

    def rejected(self, seq, chain, reason):
        with self.store.connect(True) as db:
            self.store.active(db, self.lease)
            db.execute(
                """insert or ignore into members(job,seq,path,status,error)
                values(?,?,?,'rejected',?)""",
                (self.job, seq, jsonline(chain), str(reason)[:350]),
            )

    def publish(self, seq, chain, parents, raw, fmt, body, title=None, extra=None):
        self.catalog.check_capacity()
        item = self.item
        desc = {
            **item,
            "title": title
            or (PurePosixPath(chain[-1]).stem if len(chain) > 1 else item["title"]),
            "meta": {
                **item["meta"],
                **(extra or {}),
                "container_title": item["title"],
                **(
                    {"info_hashes": self.details["info_hashes"]}
                    if "info_hashes" in self.details
                    else {}
                ),
                "member_path": chain,
                "member_index": seq,
                "container_sha256": parents,
            },
        }
        self.store.put(body, desc, raw, fmt, lease=self.lease, member=(seq, chain))

    def finish(self):
        with self.store.connect(True) as db:
            self.store.active(db, self.lease)
            row = db.execute(
                """select count(doc) saved,count(distinct doc) unique_texts,
               coalesce(sum(fresh),0) new_documents,count(*) filter(where status='rejected') rejected
               from members where job=?""",
                (self.job,),
            ).fetchone()
            summary = {
                **dict(row),
                "skipped": self.skipped,
                "expanded_bytes": self.total,
                **self.details,
            }
            summary["duplicates"] = row["saved"] - row["new_documents"]
            db.execute(
                "update bundles set summary=? where job=?",
                (jsonline(summary), self.job),
            )
        if not row["saved"]:
            raise ValueError("Нет извлечённых текстов. Проверьте журнал bundle")
        return {
            "id": None,
            "new_document": bool(row["new_documents"]),
            "new_documents": row["new_documents"],
            "bundle": summary,
        }

    def run(self, path, name, fmt):
        root = hashfile(path) if path else digest(self.item["url"].encode())
        with self.store.connect(True) as db:
            row = self.store.active(db, self.lease)
            db.execute(
                "insert or ignore into bundles(job,task,generation,sha) values(?,?,?,?)",
                (self.job, row["id"], row["generation"], root),
            )
            self.resume_until = db.execute(
                "select coalesce(max(seq),0) from members where job=?", (self.job,)
            ).fetchone()[0]
            if (
                db.execute(
                    "select sha from bundles where job=?", (self.job,)
                ).fetchone()[0]
                != root
            ):
                raise ValueError(
                    "Источник изменился за время повтора. Нужен новый запуск"
                )
        if fmt == "torrent":
            from .torrents import retrieve

            address = path.read_bytes() if path else self.item["url"]
            with retrieve(address, self.folder, self.max_files, self.text_limit) as (
                files,
                info,
            ):
                self.details = info
                self.skipped += info["unselected"]
                for part, local in files:
                    self.visit(local, [name, part], [root], kind(part))
        else:
            self.visit(path, [name], [], fmt)
        return self.finish()

    def visit(self, path, chain, parents, fmt):
        seq = self.next()
        if len(parents) > self.max_depth:
            raise Limit("Превышена глубина вложенности")
        if seq <= self.resume_until and fmt not in {"archive", "warc"}:
            with self.store.connect() as db:
                saved = db.execute(
                    "select path from members where job=? and seq=? and doc is not null",
                    (self.job, seq),
                ).fetchone()
                if saved and saved[0] == jsonline(chain):
                    return
        raw = hashfile(path)
        try:
            if fmt == "archive":
                self.archive(path, chain, parents + [raw])
                return
            if fmt == "warc":
                self.warc(path, chain, parents + [raw])
                return
            if fmt == "epub":
                if path.stat().st_size > 128 * MIB:
                    raise ValueError("EPUB больше 128 МиБ")
                body, title = epub(path, self)
                self.publish(seq, chain, parents, raw, fmt, body, title)
                return
            if path.stat().st_size > self.text_limit:
                raise ValueError("Текст превышает лимит")
            data = path.read_bytes()
            meta = {}
            if fmt == "webarchive":
                resource = plistlib.loads(data)["WebMainResource"]
                link = resource["WebResourceURL"]
                mime = resource["WebResourceMIMEType"]
                if MIME.get(mime) not in {"html", "txt"}:
                    raise ValueError("Нет текста в WebArchive")
                body, _ = extract(
                    resource["WebResourceData"],
                    link,
                    mime,
                    MIME[mime],
                    resource.get("WebResourceTextEncodingName") or "",
                )
                meta["original"] = link
            else:
                body, fmt = extract(
                    data,
                    "file" + PurePosixPath(chain[-1]).suffix,
                    "",
                    fmt,
                    self.item["charset"],
                )
            self.publish(seq, chain, parents, raw, fmt, body, extra=meta)
        except Limit:
            raise
        except (
            ValueError,
            KeyError,
            TypeError,
            LxmlError,
            zipfile.BadZipFile,
            plistlib.InvalidFileException,
            NotImplementedError,
        ) as exc:
            self.rejected(seq, chain, exc)

    @contextmanager
    def stage(self, blocks, limit):
        size = 0
        with tempfile.NamedTemporaryFile(dir=self.folder) as f:
            for block in blocks:
                size += len(block)
                self.consume(len(block))
                if size > limit:
                    raise Limit("Превышен размер вложенного файла")
                if size == len(block) or size // MIB != (size - len(block)) // MIB:
                    space(self.folder, max(len(block), MIB))
                f.write(block)
            f.flush()
            yield Path(f.name)

    def archive(self, path, chain, parents):
        from libarchive import file_reader, ArchiveError

        outer = PurePosixPath(chain[-1])
        ext = outer.suffix.lower()[1:]
        inner = None
        if ext in FILTERS:
            fmt, compression = "raw", FILTERS[ext]
            inner = outer.stem + (".tar" if ext.startswith("t") else "")
        else:
            compression = "none"
            with path.open("rb") as fd:
                prefix = fd.read(8)
            if prefix.startswith(b"Rar!\x1a\x07"):
                fmt = "all"
            elif prefix.startswith(b"7z\xbc\xaf\x27\x1c"):
                fmt = "7zip"
            elif prefix.startswith(b"PK"):
                fmt = "zip"
            elif ext == "tar":
                fmt = "tar"
            else:
                raise ValueError("Неизвестная сигнатура архива")
        try:
            with file_reader(
                str(path), format_name=fmt, filter_name=compression
            ) as entries:
                for entry in entries:
                    name = inner or entry.pathname
                    if isinstance(name, bytes):
                        name = name.decode("cp866", errors="replace")
                    if entry.isdir:
                        self.next()
                        continue
                    if not safe(name) or not entry.isreg or entry.issym or entry.islnk:
                        self.rejected(
                            self.next(),
                            chain + [str(name)[:2048]],
                            "Недопустимый путь или тип файла",
                        )
                        continue
                    child = kind(name)
                    if child in {None, "torrent"}:
                        self.next()
                        self.skipped += 1
                        continue
                    limit = (
                        maximum()
                        if child in {"archive", "warc"}
                        else 128 * MIB
                        if child == "epub"
                        else self.text_limit
                    )
                    if entry.size and entry.size > limit:
                        self.rejected(
                            self.next(), chain + [name], "Превышен размер элемента"
                        )
                        continue
                    with self.stage(entry.get_blocks(128 * 1024), limit) as local:
                        self.visit(local, chain + [name], parents, child)
        except ArchiveError as exc:
            raise ValueError("Ошибка чтения архива " + str(exc)) from exc

    def warc(self, path, chain, parents):
        from warcio.archiveiterator import ArchiveIterator
        from warcio.exceptions import ArchiveLoadFailed

        try:
            with path.open("rb") as f:
                for record in ArchiveIterator(f):
                    seq = self.next()
                    url = record.rec_headers.get_header("WARC-Target-URI") or ""
                    if (
                        record.rec_type != "response"
                        or not record.http_headers
                        or record.http_headers.get_statuscode() != "200"
                    ):
                        self.skipped += 1
                        continue
                    typ = record.http_headers.get_header("Content-Type") or ""
                    mime = typ.split(";")[0].strip().lower()
                    if (
                        MIME.get(mime)
                        not in {"txt", "html", "srt", "vtt", "fb2", "tei", "ttml"}
                        or not 0 < len(url) < 4096
                    ):
                        self.skipped += 1
                        continue
                    with self.stage(
                        chunks(record.content_stream()), self.text_limit
                    ) as temp:
                        data = temp.read_bytes()
                    try:
                        enc = re.search(r"charset=[\"\x27]?([\w-]+)", typ, re.I)
                        body, fmt = extract(
                            data, url, mime, MIME[mime], enc[1] if enc else ""
                        )
                        self.publish(
                            seq,
                            chain + [url],
                            parents,
                            digest(data),
                            fmt,
                            body,
                            url,
                            {
                                "original": url,
                                "warc_date": record.rec_headers.get_header("WARC-Date"),
                            },
                        )
                    except (ValueError, LxmlError) as exc:
                        self.rejected(seq, chain + [url], exc)
        except ArchiveLoadFailed as exc:
            raise ValueError("Не удалось прочитать WARC") from exc
