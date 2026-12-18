import bz2
from email.message import Message
import gzip
import hashlib
import io
import json
import lzma
import os
from pathlib import Path
import plistlib
import struct
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile
from zlib import crc32
import libarchive
from warcio.warcwriter import WARCWriter
from warcio.statusandheaders import StatusAndHeaders

from test_model import fake_ollama
from test_autonomy import GAPS, decision, PICK
from slovnica.collector import Collector
from slovnica.autonomy import Autonomous, Policy
from slovnica.store import Store
from slovnica.network import Result, admitted, page
from slovnica.bundles import MIB
from slovnica.discovery import captures

BASE = "https://host.example/"
TEXT = "Свет над рекой."
OTHER = "Шёл снег."
FB2 = f'<?xml version="1.0" encoding="utf-8"?><FictionBook><body><section><p>{TEXT}</p></section></body></FictionBook>'
SRT = f"1\n00:00:00,000 --> 00:00:01,000\n{OTHER}\n"


def zipped(items):
    f = io.BytesIO()
    with zipfile.ZipFile(f, "w", compression=zipfile.ZIP_STORED) as z:
        for name, data in items.items():
            z.writestr(name, data)
    return f.getvalue()


def rar():
    def header(code, flags, data):
        block = struct.pack("<BHH", code, flags, len(data) + 7) + data
        return struct.pack("<H", crc32(block) & 65535) + block

    text = TEXT.encode()
    name = b"book.txt"
    fileinfo = struct.pack(
        "<IIBIIBBHI",
        len(text),
        len(text),
        3,
        crc32(text),
        0,
        20,
        0x30,
        len(name),
        0o100644,
    )
    return (
        b"Rar!\x1a\x07\x00"
        + header(0x73, 0, bytes(6))
        + header(0x74, 0x8000, fileinfo + name)
        + text
        + header(0x7B, 0x4000, b"")
    )


def epub():
    return zipped(
        {
            "mimetype": "application/epub+zip",
            "META-INF/container.xml": '<container><rootfiles><rootfile full-path="Book/package.opf"/></rootfiles></container>',
            "Book/package.opf": """<package><metadata><title>Зима</title></metadata><manifest>
      <item id="a" media-type="application/xhtml+xml" href="a.xhtml"/>
      <item id="b" media-type="application/xhtml+xml" href="b.xhtml"/>
      </manifest><spine><itemref idref="cover"/><itemref idref="b"/><itemref idref="a"/></spine></package>""",
            "Book/a.xhtml": f"<html><body><p>{TEXT}</p></body></html>",
            "Book/b.xhtml": f'<?xml version="1.0" encoding="utf-8"?><html><body><p>{OTHER}</p></body></html>',
            "Book/toc.xhtml": "Оглавление",
        }
    )


class Tests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        self.store = Store(self.root / "data")
        self.c = Collector(
            self.store,
            {
                "texts": {
                    "adapter": "list",
                    "hosts": ["host.example"],
                    "items": [dict(title="Лиса", url=BASE + "books.zip")],
                }
            },
        )
        self.cfg = json.loads(
            (Path(__file__).resolve().parents[1] / "sources.json").read_text()
        )

    def load(self, name, data):
        path = self.root / name
        path.write_bytes(data)
        result = self.c.local(str(path))
        self.assertEqual(result["status"], "done", result)
        return result

    def test_nested_refresh_export(self):
        inside = zipped({"книга.fb2": FB2})
        data = zipped(
            {
                "папка/книга.fb2.zip": inside,
                "first.txt": "Свет  над рекой.",
                "second.srt": SRT,
                "ignored.mkv": b"video",
                "latin.txt": "no text",
            }
        )
        result = self.load("sample.zip", data)
        self.assertEqual(result["new_documents"], 2)
        self.assertEqual(result["bundle"]["duplicates"], 1)
        self.assertEqual(result["bundle"]["skipped"], 1)
        self.assertEqual(result["bundle"]["rejected"], 1)
        info = self.store.bundle(result["task"], 1)
        first = info["entries"][0]
        self.assertEqual(
            first["path"], ["sample.zip", "папка/книга.fb2.zip", "книга.fb2"]
        )
        origins = self.store.get(first["doc"])["origins"]
        self.assertEqual(
            origins[0]["meta"]["container_sha256"],
            [hashlib.sha256(x).hexdigest() for x in [data, inside]],
        )
        same = self.c.local(str(self.root / "sample.zip"))
        self.assertNotIn("new_document", same)
        self.assertEqual(same["bundle"], result["bundle"])
        refresh = self.c.local(str(self.root / "sample.zip"), refresh=True)
        self.assertEqual(refresh["new_documents"], 0)
        self.assertEqual(self.store.stats()["origins"], 3)
        self.assertEqual(self.store.export(self.root / "out")["count"], 2)
        self.assertTrue(self.store.audit()["ok"])

    def test_rar(self):
        self.assertEqual(self.load("b.rar", rar())["new_documents"], 1)

    def test_seven(self):
        p = self.root / "source.7z"
        with libarchive.file_writer(str(p), "7zip") as w:
            w.add_file_from_memory("b.txt", len(TEXT.encode()), TEXT.encode())
        self.assertEqual(self.load("book.7z", p.read_bytes())["new_documents"], 1)

    def test_tar_paths_links_and_standalone_compression(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for name in ("../escape.txt", "/outside.txt", "safe.txt"):
                entry = tarfile.TarInfo(name)
                entry.size = len(TEXT.encode())
                tar.addfile(entry, io.BytesIO(TEXT.encode()))
            link = tarfile.TarInfo("link.txt")
            link.type = tarfile.SYMTYPE
            link.linkname = "/outside.txt"
            tar.addfile(link)
        for ext, compress in (
            ("gz", gzip.compress),
            ("xz", lzma.compress),
            ("bz2", bz2.compress),
        ):
            result = self.load("test.tar." + ext, compress(buf.getvalue()))
            self.assertEqual(result["bundle"]["rejected"], 3)
            self.assertEqual(result["bundle"]["saved"], 1)
            self.assertEqual(
                self.load("test.txt." + ext, compress(OTHER.encode()))["bundle"][
                    "saved"
                ],
                1,
            )
        self.assertFalse((self.root / "escape.txt").exists())

    def test_epub_one_spine(self):
        r = self.load("title.epub", epub())
        entry = self.store.bundle(r["task"])["entries"][0]
        doc = self.store.get(entry["doc"])
        self.assertEqual(doc["title"], "Зима")
        self.assertEqual(r["bundle"]["missing_covers"], 1)
        self.assertEqual(doc["text"], OTHER + "\n\n" + TEXT)
        self.assertEqual(
            self.load("novel.zip", zipped({"b.epub": epub()}))["bundle"]["duplicates"],
            1,
        )

    def test_apple(self):
        data = plistlib.dumps(
            {
                "WebMainResource": {
                    "WebResourceURL": BASE,
                    "WebResourceMIMEType": "text/html",
                    "WebResourceData": f"<html><body><p>{TEXT}</p></body></html>".encode(),
                }
            }
        )
        r = self.load("apple.webarchive", data)
        doc = self.store.get(self.store.bundle(r["task"])["entries"][0]["doc"])
        self.assertEqual(doc["text"], TEXT)
        self.assertEqual(doc["origins"][0]["meta"]["original"], BASE)

    def test_warc_gz(self):
        f = io.BytesIO()
        writer = WARCWriter(f, gzip=True)
        for n, typ in enumerate(["text/plain", "audio/mpeg", "text/plain"]):
            h = StatusAndHeaders("200 OK", [("Content-Type", typ)], protocol="HTTP/1.0")
            record = writer.create_warc_record(
                BASE + str(n),
                "response",
                payload=io.BytesIO(TEXT.encode()),
                http_headers=h,
            )
            writer.write_record(record)
            record.raw_stream.close()
        r = self.load("test.warc.gz", f.getvalue())
        self.assertEqual(r["bundle"]["saved"], 2)
        self.assertEqual(r["bundle"]["skipped"], 1)
        self.assertEqual(r["new_documents"], 1)

    def test_limits_and_cleanup(self):
        for env, data in (
            ({"SLOVNICA_MEMBERS": "1"}, zipped({"b.txt": TEXT})),
            ({"SLOVNICA_DEPTH": "1"}, zipped({"a.zip": zipped({"b.txt": TEXT})})),
            ({"SLOVNICA_EXPANDED_MIB": "1"}, zipped({"b.txt": TEXT * MIB})),
        ):
            with patch.dict(os.environ, env):
                p = self.root / "a.zip"
                p.write_bytes(data)
                result = self.c.local(str(p), refresh=True)
                self.assertEqual(result["status"], "failed", result)
                self.assertFalse(list((self.store.home / "spool").iterdir()))
        self.assertFalse(self.store.stats()["documents"])

    def test_large_http_stream(self):
        class Stream(io.BytesIO):
            headers = Message()

            def geturl(self):
                return BASE + "b.zip"

            def read(self, n):
                assert n <= MIB
                return super().read(n)

        data = zipped({"video.mp4": bytes(17 * MIB), "book.txt": TEXT})
        f = Stream(data)
        f.headers["Content-Type"] = "application/zip"
        f.headers["Content-Length"] = str(len(data))
        with (
            patch("slovnica.network.validate"),
            patch.object(self.c.net.loader, "open", return_value=f),
        ):
            result = self.c.fetch("texts", BASE + "b.zip", "Книга")
        self.assertEqual(result["new_documents"], 1, result)
        self.assertEqual(result["bundle"]["skipped"], 1)

    def test_model_autonomous_bundle(self):
        data = zipped({"alpha.txt": TEXT, "copy.txt": TEXT, "other.srt": SRT})
        self.c.net = lambda u, s: Result(data, "application/zip")
        auto = Autonomous(self.c, Policy(interval=60))
        with fake_ollama([GAPS, decision(), PICK]):
            r = auto.step()
        self.assertEqual(r["status"], "collected", r)
        outcome = auto.status()["history"][0]["outcome"]
        self.assertEqual(
            [outcome[k] for k in ("selected", "new_ready", "duplicates")], [1, 2, 1]
        )

    def test_admission(self):
        url = "magnet:?xt=urn:btih:" + "0" * 40
        self.assertFalse(admitted(url, self.cfg["torrents"]))
        self.assertTrue(admitted(url, dict(adapter="torrent", items=[dict(url=url)])))
        self.assertFalse(
            admitted("https://archive.org.example/foo", self.cfg["archive"])
        )
        self.assertTrue(
            admitted("https://ia123.us.archive.org/foo", self.cfg["archive"])
        )
        with self.assertRaises(ValueError):
            self.c.fetch("texts", "file:///input.zip", "Книга")
        self.c.net = lambda u, src: Result(b"abc", "application/x-bittorrent")
        self.assertEqual(
            self.c.fetch("texts", BASE + "book.torrent", "Книга")["status"], "failed"
        )

    def test_archive_lookup(self):
        payload = TEXT.encode()

        def net(url, s):
            if "/advancedsearch.php?" in url:
                return Result(
                    json.dumps(
                        {"response": {"docs": [{"identifier": "b"}], "numFound": 1}}
                    ).encode(),
                    "application/json",
                )
            if "/metadata/" in url:
                obj = dict(
                    metadata=dict(title="Свет", creator="Автор"),
                    files=[
                        dict(name="book.pdf"),
                        dict(name="private.txt", private="true"),
                        dict(
                            name="book_djvu.txt", sha1=hashlib.sha1(payload).hexdigest()
                        ),
                    ],
                )
                return Result(json.dumps(obj).encode(), "application/json")
            self.assertTrue(url.endswith("/b/book_djvu.txt"))
            return Result(payload, "text/plain")

        self.c = Collector(self.store, self.cfg, net)
        r = self.c.online("archive", "Свет", 1)[0]
        self.assertEqual(self.store.get(r["id"])["text"], TEXT)
        self.assertEqual(self.c.online("archive", "id:b", 1)[0]["id"], r["id"])

    def test_wayback_and_cdx(self):
        stamp = "20210601000000"
        source = self.cfg["wayback"]
        raw = [
            ["timestamp", "original", "mimetype", "statuscode", "digest"],
            [stamp, BASE, "text/html", "200", "a"],
            [stamp, BASE, "text/html", "200", "a"],
        ]
        hits, _ = page(
            lambda u, s: Result(json.dumps(raw).encode(), "application/json"),
            source,
            None,
            3,
            BASE,
        )
        self.assertEqual(len(hits), 1)
        self.assertIn(stamp + "id_/", hits[0]["url"])

        def net(u, s):
            if "cdx/" in u:
                raise OSError("503")
            if "wayback/available" in u:
                a = {
                    "archived_snapshots": {
                        "closest": {
                            "timestamp": stamp,
                            "status": "200",
                            "available": True,
                        }
                    }
                }
                return Result(json.dumps(a).encode(), "application/json")
            self.assertEqual(u, f"https://web.archive.org/web/{stamp}id_/{BASE}")
            return Result(f"<p>{TEXT}</p>".encode(), "text/html")

        cat = Collector(self.store, self.cfg, net)
        doc = self.store.get(cat.online("wayback", BASE, 1)[0]["id"])
        self.assertEqual(doc["origins"][0]["meta"]["timestamp"], stamp)
        self.assertEqual(doc["text"], TEXT)
        with self.assertRaises(ValueError):
            captures(net, source, BASE + "video.mp4", 1)

    def test_rss_and_archive_torrent_discovery(self):
        feed = '<rss><channel><item><title>Книги</title><enclosure url="books.torrent"/></item><item><title>Видео</title><enclosure url="x.mp4"/></item></channel></rss>'
        src = dict(adapter="torrent", rss=BASE + "feed", hosts=["host.example"])
        rows, _ = page(
            lambda u, s: Result(feed.encode(), "application/rss+xml"), src, None
        )
        self.assertEqual([r["url"] for r in rows], [BASE + "books.torrent"])
        cfg = dict(self.cfg["archive"], transport="torrent")
        files = [{"name": "single.txt"}, {"name": "b_archive.torrent"}]
        rows, _ = page(
            lambda u, s: Result(
                json.dumps(dict(files=files)).encode(), "application/json"
            ),
            cfg,
            None,
            1,
            "id:b",
        )
        self.assertEqual(
            rows[0]["url"], "https://archive.org/download/b/b_archive.torrent"
        )

    def test_partial_retry(self):
        data = zipped({"one.txt": TEXT, "two.txt": OTHER})
        self.c.net = lambda u, s: Result(data, "application/zip")
        original = self.store.put

        def interrupted(body, *args, **kwargs):
            if body == OTHER:
                raise OSError("Temporary failure")
            return original(body, *args, **kwargs)

        with patch.object(self.store, "put", interrupted):
            result = self.c.fetch("texts", BASE + "bundle.zip", "Книги")
        self.assertEqual(result["status"], "retry", result)
        self.assertEqual(self.store.stats()["origins"], 1)
        with self.store.connect(True) as db:
            db.execute(
                "update job_tasks set scheduled_for='2000-01-01 00:00:00' where id=?",
                (result["job_id"],),
            )
        with patch.object(self.store, "put", wraps=original) as put:
            final = self.c.work(result["task"])
        self.assertEqual(final["status"], "done", final)
        self.assertEqual(put.call_count, 1)
        self.assertEqual(final["new_documents"], 2)
        self.assertEqual(self.store.stats()["origins"], 2)
