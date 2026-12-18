"""Real PyJobKit SQLite, fake catalog responses and a local Ollama protocol server."""

import fcntl
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_model import fake_ollama

from slovnica.autonomy import Autonomous, Policy, inventory, measure
from slovnica.collector import Collector
from slovnica.network import Result
from slovnica.store import Store

BASE = "https://library.example.org/"
GAPS = {
    "gaps": [
        {"focus": "Стихи Пушкина", "probe": "Пушкин"},
        {"focus": "Сказки о лисе", "probe": "лиса"},
    ]
}
PICK = {"ids": [1]}


def decision(query="Лиса", source="texts", gap_id=2):
    return {
        "gap_id": gap_id,
        "reason": "В каталоге мало народных сказок",
        "searches": [{"source": source, "query": query}],
    }


def item(name, i, **meta):
    return {"url": BASE + str(i) + ".txt", "title": name, "meta": meta}


class TestAutonomy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.items = [
            item("Лиса и волк", 1),
            item("Лиса и журавль", 2),
            item("Пушкин", 3, year=1822, author="Пушкин"),
        ]
        self.sources = {
            "texts": {
                "adapter": "list",
                "hosts": ["library.example.org"],
                "kind": "folklore",
                "items": self.items,
            },
            "off": {
                "adapter": "list",
                "autonomous": False,
                "hosts": ["other.example.org"],
                "items": [],
            },
        }
        self.urls = []
        self.now = time.time()
        self.replies = {
            "1": "Первый текст сказки про лисицу.",
            "2": "Второй текст про журавля.",
            "3": "В тишине, под старым дубом.",
        }
        self.restart()

    def restart(self, **opts):
        self.store = Store(self.path)
        self.c = Collector(self.store, self.sources, self.net)
        self.a = Autonomous(self.c, Policy(interval=60, **opts), clock=lambda: self.now)

    def net(self, url, source):
        self.urls.append(url)
        data = self.replies[url.split("/")[-1].split(".")[0]]
        if isinstance(data, Exception):
            raise data
        return Result(data.encode(), "text/plain", url=url)

    def cycle(self, *replies):
        with fake_ollama(list(replies)) as calls:
            report = self.a.step()
        return report, calls

    def test_reasoning_uses_existing_coverage_and_feedback(self):
        self.c.work(self.c.register("texts", [self.items[2]])[0])
        report, calls = self.cycle(GAPS, decision(), PICK)
        self.assertEqual(report["status"], "collected", report)
        self.assertEqual(len(calls), 3)
        payloads = [json.loads(body["messages"][1]["content"]) for _, body in calls]
        profile = payloads[0]["catalog"]
        self.assertEqual(profile["documents"], {"ready": 1})
        self.assertEqual(profile["periods_by_metadata"], {"19 век": 1})
        self.assertEqual(profile["top_known_authors"], {"Пушкин": 1})
        self.assertEqual([o["source"] for o in profile["sources"]], ["texts"])
        self.assertEqual([g["local"]["ready"] for g in payloads[1]["gaps"]], [1, 0])
        self.assertEqual(len(payloads[2]["candidates"]), 2)
        self.assertNotIn("В тишине", json.dumps(calls, ensure_ascii=False))
        self.assertEqual(report["after_probe"]["ready"], 1)
        self.assertEqual(report["outcome"]["new_ready"], 1)
        self.now += 61
        self.restart()
        report, calls = self.cycle(GAPS, decision("Журавль"), PICK)
        data = json.loads(calls[0][1]["messages"][1]["content"])
        self.assertEqual(data["recent_rounds"][0]["outcome"]["new_ready"], 1)
        self.assertEqual(report["outcome"]["new_ready"], 1)
        self.assertEqual(self.urls, [BASE + "3.txt", BASE + "1.txt", BASE + "2.txt"])
        self.assertEqual(self.store.export(self.path / "export")["count"], 3)

    def test_duplicate_content_distinct_urls(self):
        self.replies["2"] = self.replies["1"]
        report, _ = self.cycle(GAPS, decision(), {"ids": [1, 2]})
        self.assertEqual(report["outcome"]["duplicates"], 1)
        self.assertEqual(report["outcome"]["new_ready"], 1)
        self.assertEqual(self.store.stats()["origins"], 2)
        self.assertEqual(self.store.stats()["queue"]["jobs"], {"success": 2})
        self.assertEqual(self.store.export(self.path / "batch")["count"], 1)

    def test_review_is_not_ready(self):
        original = " ".join(
            "Параграф " + str(i) + " про деревья в Сибири." for i in range(180)
        )
        self.replies["1"] = original
        self.replies["2"] = original.replace("120 про", "120 не про")
        report, _ = self.cycle(GAPS, decision(), {"ids": [1, 2]})
        self.assertEqual(report["outcome"]["new_review"], 1)
        self.assertEqual(report["outcome"]["new_ready"], 1)
        self.assertEqual(measure(self.store, "Лиса")["review"], 1)
        self.assertEqual(self.store.export(self.path / "batch")["count"], 1)

    def test_interval_cooldown_and_rolling_quota(self):
        self.restart(limit=3, daily=2)
        first, _ = self.cycle(GAPS, decision(), PICK)
        self.assertEqual(first["limit"], 2)
        self.restart(limit=3, daily=2)
        self.assertEqual(self.a.step()["status"], "waiting")
        self.now += 61
        repeat, calls = self.cycle(GAPS, decision("  ЛИСА! "))
        self.assertEqual(repeat["status"], "cooldown")
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(self.urls), 1)
        self.now += 61
        self.assertEqual(self.a.step()["status"], "waiting")
        self.now += 60
        last, _ = self.cycle(GAPS, decision("Лиса журавль"), PICK)
        self.assertEqual(last["limit"], 1)
        self.now += 61
        self.assertEqual(self.a.step()["status"], "budget")
        self.now += 86400
        self.assertEqual(self.a.status()["last_24h"]["selected"], 0)
        self.assertEqual(
            self.cycle(GAPS, decision("Пушкин", gap_id=1), PICK)[0]["status"],
            "collected",
        )

    def test_no_result_backoff_and_round_limit(self):
        self.restart(rounds=2)
        self.items.clear()
        report, calls = self.cycle(GAPS, decision())
        self.assertEqual(report["status"], "no_candidates")
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.a.status()["misses"], 1)
        self.now += 121
        report, _ = self.cycle({"gaps": []})
        self.assertEqual(report["status"], "no_gap")
        self.assertEqual(self.a.status()["misses"], 2)
        self.now += 241
        self.assertEqual(self.a.step()["status"], "budget")

    def test_daemon_detection_and_live_stage(self):
        self.assertFalse(self.a.status()["daemon_running"])
        with self.a.daemon() as running:
            self.assertTrue(running)
            self.assertTrue(Autonomous(self.c).status()["daemon_running"])
            with self.a.daemon() as second:
                self.assertFalse(second)

            def observe(*args):
                self.assertEqual(self.a.status()["history"][0]["stage"], "select")
                return []

            with patch("slovnica.autonomy.choose", side_effect=observe):
                r, _ = self.cycle(GAPS, decision())
            self.assertEqual(r["status"], "no_match")
        self.assertFalse(self.a.status()["daemon_running"])

    def test_pause_and_process_lock(self):
        with (self.path / "autonomous.lock").open("a") as other:
            fcntl.flock(other, fcntl.LOCK_EX)
            self.assertEqual(self.a.step()["status"], "busy")
        self.a.pause(True)
        self.restart()
        self.assertEqual(self.a.step()["status"], "paused")
        self.assertFalse(self.a.status()["history"])
        self.a.pause(False)
        with patch(
            "slovnica.autonomy.choose",
            side_effect=lambda *a: (self.a.pause(True), a[2][:1])[1],
        ):
            report, _ = self.cycle(GAPS, decision())
        self.assertEqual(report["status"], "paused")
        self.assertFalse(self.c.jobs())

    def test_low_disk_and_failure_do_not_invent_text(self):
        with patch.dict(os.environ, SLOVNICA_RESERVE_MIB="999999999999999"):
            report, calls = self.cycle()
        self.assertEqual(report["status"], "error")
        self.assertEqual(calls, [])
        self.now += 125
        report, _ = self.cycle(503)
        self.assertEqual(report["status"], "error")
        self.now += 250
        report, _ = self.cycle(GAPS, decision(source="off"))
        self.assertEqual(report["status"], "error")
        self.assertFalse(self.urls)
        self.assertFalse(self.c.jobs())

    def test_interrupted_after_registration_recovers_without_model(self):
        with (
            patch.object(self.c, "work_many", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.cycle(GAPS, decision(), PICK)
        self.restart()
        self.assertEqual(self.a.status()["last_24h"]["selected"], 1)
        recovered, calls = self.cycle()
        self.assertEqual(recovered["status"], "recovered")
        self.assertEqual(calls, [])
        last = self.a.status()["history"][0]
        self.assertEqual(last["status"], "interrupted")
        self.assertEqual(last["outcome"]["new_ready"], 1)
        self.assertEqual(self.urls, [BASE + "1.txt"])

    def test_deferred_retry_does_not_consume_second_slot(self):
        self.replies["1"] = TimeoutError("Источник недоступен")
        res, _ = self.cycle(GAPS, decision(), PICK)
        self.assertEqual(res["outcome"]["pending"], 1)
        self.replies["1"] = "Результат после перезапуска."
        self.restart()
        with self.store.connect(True) as db:
            db.execute(
                "update job_tasks set scheduled_for='2001-01-01 00:00:00.000000'"
            )
        recovered, calls = self.cycle()
        self.assertFalse(calls)
        self.assertEqual(recovered["status"], "recovered")
        self.assertEqual(self.a.status()["history"][0]["outcome"]["new_ready"], 1)
        self.assertEqual(self.a.status()["last_24h"], {"selected": 1, "rounds": 1})

    def test_cold_start_and_unknown_selection_rejected(self):
        res, _ = self.cycle({"gaps": []})
        self.assertEqual(res["status"], "error")
        self.now += 125
        res, _ = self.cycle(GAPS, decision(), {"ids": [99]})
        self.assertEqual(res["status"], "error")
        self.assertFalse(self.urls)
        self.assertFalse(self.c.jobs())

    def test_replan_when_queries_blocked(self):
        self.sources["letters"] = {
            "adapter": "list",
            "hosts": ["library.example.org"],
            "kind": "letter",
            "items": [item("Письма из деревни", 3)],
        }
        self.restart()
        self.cycle(GAPS, decision(), PICK)
        self.now += 61
        alternate = {
            "alternatives": [
                {
                    "focus": "Переписка",
                    "probe": "письма",
                    "reason": "Пока нет переписки",
                    "search": {"source": "letters", "query": "Письма из деревни"},
                }
            ]
        }
        report, calls = self.cycle(GAPS, decision(), alternate, PICK)
        self.assertEqual(len(calls), 4)
        self.assertEqual(report["blocked"], 1)
        self.assertEqual(report["focus"], "Переписка")
        self.assertEqual(report["replanned_from"]["gap_id"], 2)
        self.assertEqual(report["outcome"]["new_ready"], 1)
        self.assertEqual(self.urls, [BASE + "1.txt", BASE + "3.txt"])

    def test_about_author_is_not_by_author(self):
        self.items[:] = [
            item("Пушкин и его эпоха (Коровин)", 1),
            item("Пушкин в ссылке", 2, author="Коровин"),
            item("Узник", 3, author="А. С. Пушкин"),
        ]
        self.restart(author="Пушкин")
        report, calls = self.cycle(GAPS, decision("Пушкин", gap_id=1), PICK)
        self.assertEqual(report["author_rejected"], 2)
        self.assertEqual(report["candidates"], 1)
        self.assertEqual(self.urls, [BASE + "3.txt"])
        self.assertEqual(
            json.loads(calls[2][1]["messages"][1]["content"])["candidates"][0]["id"], 1
        )

    def test_model_can_request_surname(self):
        from slovnica.autonomy import by_author

        sources = {"wiki": {"adapter": "wikisource"}}
        self.assertFalse(
            by_author(
                {"title": "«Этот самый Пушкин...» (Коровин)", "source": "wiki"},
                sources,
                "Пушкин",
            )
        )
        self.assertTrue(
            by_author({"title": "Узник (Пушкин)", "source": "wiki"}, sources, "Пушкин")
        )
        self.assertFalse(
            by_author({"title": "О Пушкине", "source": "wiki"}, sources, "Пушкин")
        )
        d = decision("Лиса", gap_id=2)
        d.update(author="Крылов")
        report, _ = self.cycle(GAPS, d)
        self.assertEqual(report["status"], "no_candidates")
        self.assertFalse(self.urls)

    def test_no_permitted_sources(self):
        self.sources["texts"]["autonomous"] = False
        self.restart()
        res, calls = self.cycle()
        self.assertEqual(res["status"], "no_sources")
        self.assertEqual(calls, [])
        self.assertEqual(inventory(self.store, {})["sources"], [])

    def test_search_beyond_known_first_ten(self):
        rows = [item("Сказка " + str(i), i) for i in range(11)]
        self.items[:] = rows
        for i in range(11):
            self.replies[str(i)] = "Разные сказки под номером " + str(i)
        self.c.work_many(self.c.register("texts", rows[:10]))
        report, _ = self.cycle(GAPS, decision("Сказка"), PICK)
        self.assertEqual(report["candidates"], 1)
        self.assertEqual(report["outcome"]["new_ready"], 1)
        self.assertEqual(len(self.urls), 11)
