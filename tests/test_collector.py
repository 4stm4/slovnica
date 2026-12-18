from __future__ import annotations
import json
import unittest
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from slovnica.collector import Collector
from slovnica.store import Store
from slovnica.formats import extract, digest, text_id
from slovnica.network import Result

BASE = "https://library.example.org/"
TXT = "В лесу тихо.\nСлышно, как бежит ручей."
SRT = "1\n00:00:05,000 --> 00:00:07,500\n<i>В лесу тихо.</i>\n\n2\n00:00:08,000 --> 00:00:09,800\nСлышно, как бежит ручей."
VTT = "WEBVTT\n\nпервая\n00:01.111 --> 00:03.999 align:start\nВ лесу тихо.\n\n00:05.000 --> 00:09.499\nСлышно, как бежит ручей."
RSS = """<rss xmlns:podcast="https://podcastindex.org/namespace/1.0"><channel>
<language>ru-RU</language>
<item><title>Речка</title><guid>ep1</guid><enclosure url="https://library.example.org/movie.mp4"/>
<podcast:transcript url="a.srt" type="application/x-subrip"/>
<podcast:transcript url="a.vtt" type="text/vtt"/>
<podcast:transcript url="en.vtt" language="en" type="text/vtt"/></item>
<item><title>Только звук</title><guid>ep2</guid><enclosure url="https://library.example.org/b.mp3"/></item>
</channel></rss>"""


class Fixture:
    def __init__(self):
        self.calls = []
        self.pages = {
            "show.xml": RSS,
            "a.srt": SRT,
            "a.vtt": VTT,
            "one.txt": TXT,
            "two.txt": "Ветер в поле.",
        }

    def __call__(self, url, src):
        self.calls.append(url)
        if "/w/api.php?" in url:
            second = "apcontinue" in parse_qs(urlsplit(url).query)
            d = {
                "query": {
                    "allpages": [
                        {
                            "title": "Два" if second else "Один",
                            "pageid": 2 if second else 1,
                        }
                    ]
                }
            }
            if not second:
                d["continue"] = {"apcontinue": "Два", "continue": "-||"}
            return Result(json.dumps(d).encode(), "application/json", url=url)
        if "/wiki/" in url:
            return Result(
                (
                    '<div class="mw-parser-output"><p>Текст '
                    + str(len(self.calls))
                    + "</p></div>"
                ).encode(),
                "text/html",
                url=url,
            )
        value = self.pages[url[len(BASE) :]]
        if isinstance(value, Exception):
            raise value
        return Result(value.encode(), "text/plain", url=url)


class TestCatalog(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root)
        self.net = Fixture()
        self.cfg = {
            "p": dict(
                adapter="podcast", hosts=["library.example.org"], url=BASE + "show.xml"
            ),
            "m": dict(
                adapter="manifest",
                hosts=["library.example.org"],
                url=BASE + "items.jsonl",
            ),
            "w": dict(adapter="wikisource", hosts=["ru.wikisource.org"]),
            "o": dict(
                adapter="opds", hosts=["library.example.org"], url=BASE + "books"
            ),
        }
        self.c = Collector(self.store, self.cfg, self.net)

    def put(self, text=TXT, title="Сборник", path="original"):
        return self.store.put(
            text,
            dict(source="p", title=title, url=BASE + path),
            digest(text.encode()),
            "txt",
        )

    def test_subtitles_and_no_media(self):
        r = self.c.sync("p", 10)
        self.assertEqual(r["tasks"], {"done": 2, "no_text": 1})
        self.assertEqual(
            self.net.calls, [BASE + "show.xml", BASE + "a.srt", BASE + "a.vtt"]
        )
        self.assertEqual(self.store.stats()["origins"], 2)
        self.assertEqual(self.store.get(text_id(TXT))["text"], TXT)
        self.assertEqual(len(list(self.store.objects.rglob("*.txt"))), 1)
        self.assertEqual(
            len(self.store.search("речка бежит", source="p", kind="transcript")), 1
        )

    def test_resume_after_restart(self):
        self.c.sync("p", 1)
        self.c = Collector(Store(self.root), self.cfg, self.net)
        self.c.sync("p", 1)
        self.c.sync("p", 1)
        self.assertEqual(len(self.net.calls), 3)
        self.assertEqual(self.store.stats()["origins"], 2)

    def test_cursor_kept_on_restart(self):
        self.assertFalse(self.c.sync("w", 1)["end_of_listing"])
        self.assertTrue(
            Collector(Store(self.root), self.cfg, self.net).sync("w", 1)[
                "end_of_listing"
            ]
        )
        self.assertIn("apcontinue=", self.net.calls[2])
        self.assertEqual(self.store.stats()["documents"], {"ready": 2})

    def test_origin_and_format_independent(self):
        a = self.put()
        b = self.put(
            "  " + TXT.replace("\n", "  \n\n") + " ", "Второе название", "else"
        )
        self.assertFalse(b["new_document"])
        self.assertEqual(a["id"], b["id"])
        self.assertEqual(self.store.search("второе тихо")[0]["id"], a["id"])
        self.assertEqual(self.store.search("тихо", source="m"), [])

    def test_semantic_symbols_preserved(self):
        variants = [
            "всё",
            "все",
            "Всё",
            "все́",
            "1–2",
            "1+2",
            "1−2",
            "идёт",
            "не идёт",
            "ѣсть",
            "есть",
        ]
        self.assertEqual(len({text_id(s) for s in variants}), len(variants))
        self.assertEqual(text_id("е\u0308"), text_id("ё"))

    def test_changed_edition_review_and_export(self):
        a = " ".join("Параграф " + str(i) + " о деревьях Сибири." for i in range(170))
        b = a.replace("120 о", "120 не о")
        self.put(a)
        second = self.put(b, "Второе издание")
        self.assertEqual(second["state"], "review")
        self.assertEqual(self.store.export(self.root / "a")["count"], 1)
        first = self.store.get(second["id"])
        self.assertEqual(first["next_offset"], 4000)
        rest = self.store.get(second["id"], start=first["next_offset"])
        self.assertIsNone(rest["next_offset"])
        self.assertEqual(first["text"] + rest["text"], b)
        self.store.review(second["id"], "ready", "Уточнение в параграфе 120")
        self.assertEqual(self.store.export(self.root / "b")["count"], 2)

    def test_refrain_preserved(self):
        poem = "На реке.\nНа реке.\nНа реке."
        self.assertEqual(self.store.get(self.put(poem)["id"])["text"], poem)

    def test_race_one_document(self):
        with ThreadPoolExecutor(5) as pool:
            out = list(pool.map(lambda i: self.put(path=str(i)), range(7)))
        self.assertEqual(sum(int(t["new_document"]) for t in out), 1)
        self.assertEqual(self.store.stats()["origins"], 7)

    def test_snapshot_hashes_and_no_overwrite(self):
        self.c.sync("p")
        root = self.root / "snap"
        first = self.store.export(root)
        self.assertEqual(self.store.export(self.root / "snap2"), first)
        row = json.loads((root / "sources.jsonl").read_text())
        self.assertEqual(len(row["origins"]), 2)
        self.assertEqual(row["sha256"], digest((root / row["path"]).read_bytes()))
        with self.assertRaises(FileExistsError):
            self.store.export(root)

    def test_rejected_media(self):
        self.assertEqual(
            self.c.fetch("p", BASE + "movie.mp4", "Фильм")["status"], "no_text"
        )
        self.assertEqual(self.net.calls, [])
        with self.assertRaises(ValueError):
            self.c.fetch("p", "https://unregistered.example/a", "Сайт")
        with self.assertRaises(ValueError):
            extract(b"ID3abc", BASE + "a.txt", "text/plain")

    def test_feed_failure_isolation(self):
        self.net.pages["items.jsonl"] = "\n".join(
            json.dumps(d)
            for d in [
                {"url": BASE + "missing.txt", "title": "Нет файла"},
                {"url": BASE + "one.txt", "title": "Хорошая запись"},
                {"title": "Пустой адрес"},
            ]
        )
        r = self.c.sync("m")
        self.assertEqual(r["tasks"], {"invalid": 1, "failed": 1, "done": 1})
        self.net.pages["missing.txt"] = "Восстановленный текст."
        self.assertTrue(
            self.c.retry(self.c.jobs(status="failed")[0]["id"])["new_document"]
        )

    def test_versions(self):
        r = self.c.fetch("m", BASE + "one.txt", "Файл")
        self.net.pages["one.txt"] = "Изменённый источник."
        self.assertEqual(r["id"], self.c.fetch("m", BASE + "one.txt", "Файл")["id"])
        self.assertNotEqual(
            r["id"], self.c.fetch("m", BASE + "one.txt", "Файл", refresh=True)["id"]
        )
        self.assertEqual(self.store.stats()["origins"], 2)

    def test_opds_only_text(self):
        self.net.pages[
            "books"
        ] = """<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Книга</title>
        <link rel="http://opds-spec.org/acquisition" href="one.txt" type="text/plain"/>
        <link rel="http://opds-spec.org/acquisition" href="track.mp3" type="audio/mpeg"/>
        </entry></feed>"""
        self.c.sync("o")
        self.assertEqual(self.net.calls, [BASE + "books", BASE + "one.txt"])
        self.assertEqual(self.store.search("книга")[0]["id"], text_id(TXT))

    def test_format_matrix(self):
        cases = {
            "segments": '{"segments":[{"body":"Река"}]}',
            "fb2": "<FictionBook><body><p>Река</p></body></FictionBook>",
            "tei": "<TEI><text><body><p>Река</p></body></text></TEI>",
            "ttml": '<tt><body><div><p begin="0s">Река</p></div></body></tt>',
            "ass": "[Events]\nDialogue: 0,0,1,d,0,0,0,0,0,Река",
            "html": "<html><body><nav>Меню</nav><article><p>Река</p><script>Мусор</script></article></body></html>",
        }
        for fmt, doc in cases.items():
            with self.subTest(format=fmt):
                self.assertEqual(extract(doc.encode(), BASE + "f", "", fmt)[0], "Река")

    def test_full_rescan_updates_later_pages(self):
        self.c.sync("w", 1)
        self.c.sync("w", 1)
        self.c.sync("w", 1, refresh=True)
        self.c.sync("w", 1)
        self.assertEqual(self.store.stats()["documents"], {"ready": 4})

    def test_malformed_jsonl_does_not_stop_feed(self):
        self.net.pages["items.jsonl"] = "{broken\n" + json.dumps(
            {"url": BASE + "one.txt", "title": "Книга"}
        )
        self.assertEqual(self.c.sync("m")["tasks"], {"invalid": 1, "done": 1})

    def test_disk_pause_and_resume(self):
        from unittest.mock import patch

        with patch.dict("os.environ", SLOVNICA_RESERVE_MIB="999999999999999"):
            with self.assertRaises(OSError):
                self.c.sync("p", 1)
        self.assertEqual(self.store.stats()["tasks"]["queued"], 2)
        self.c.sync("p")
        self.assertEqual(self.store.stats()["documents"], {"ready": 1})

    def test_multiple_content_blocks(self):
        page = '<div class="mw-parser-output">Заголовок</div><main><div class="mw-parser-output"><p>Содержимое статьи</p></div></main>'
        self.assertEqual(
            extract(page.encode(), BASE + "f", "text/html", "wiki")[0],
            "Содержимое статьи",
        )

    def test_integrity(self):
        a = self.put()
        self.assertTrue(self.store.audit()["ok"])
        self.store.path(a["id"]).write_bytes(b"bad")
        self.assertFalse(self.store.audit()["ok"])
        with self.assertRaises(IOError):
            self.store.export(self.root / "corrupt")
        self.assertFalse((self.root / "corrupt").exists())


if __name__ == "__main__":
    unittest.main()
