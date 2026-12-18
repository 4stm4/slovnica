"""Real browser + real server using an isolated temporary database and test files.
Requires Playwright, CHROMIUM_PATH and optionally SLOVNICA_PYTHON (server Python).
"""

import io
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from zipfile import ZipFile

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
SERVER = os.getenv("SLOVNICA_PYTHON", sys.executable)
TEST_TEXT = "Это письмо пришло из Челябинска. Утро выдалось ясным."
SEED = """
from slovnica.collector import Collector
import json,time
c=Collector.configured()
c.store.missed("archive","Письмо из Челябинска")
with c.store.connect(True) as db:
 db.execute("insert into auto_rounds(started,ended,status,report) values(?,?,?,?)",(time.time(),time.time(),"no_candidates",json.dumps({"focus":"Переписка","searches":[{"source":"archive","query":"письма"}]})))
"""


def check(t, folder, base):
    failures = []
    t.set_default_timeout(11000)
    t.on("pageerror", lambda err: failures.append(str(err)))
    t.on(
        "response",
        lambda r: failures.append([r.status, r.url]) if r.status >= 400 else None,
    )
    t.goto(base, wait_until="networkidle")
    expect(t.locator(".empty h2")).to_contain_text("пока пуст")
    t.click('a[href="#missing"]')
    expect(t.locator(".entry.missing")).to_have_count(2)
    t.locator(".entry.missing", has_text="Письмо из").locator("[data-fill]").click()
    t.set_input_files(
        "#files",
        {"name": "Письмо.txt", "mimeType": "text/plain", "buffer": TEST_TEXT.encode()},
    )
    t.fill("#author", "Автор Писем")
    t.fill("#year", "1905")
    t.select_option("#kind", "letter")
    t.click("#send")
    expect(t.locator(".entry.uploads").first).to_contain_text(
        "Пропуск заполнен", timeout=15000
    )
    expect(t.locator("#gapBadge")).to_have_text("1")
    t.click('nav a[href="#catalog"]')
    expect(t.locator(".entry.catalog")).to_have_count(1)
    t.fill("#query", "Автор Челябинска")
    t.wait_for_timeout(500)
    for key, value in [
        ("source", "_upload"),
        ("fmt", "txt"),
        ("state", "ready"),
        ("kind", "letter"),
    ]:
        t.select_option(f'[data-filter="{key}"]', value)
        t.wait_for_timeout(150)
    t.select_option('[data-filter="state"]', "review")
    expect(t.locator(".empty h2")).to_contain_text("Ничего")
    t.select_option('[data-filter="state"]', "")
    t.click(".entry.catalog")
    expect(t.locator("article")).to_have_text(TEST_TEXT)
    with t.expect_download() as pending:
        t.click("#readFoot [download]")
    assert pending.value.path().read_text(encoding="utf-8") == TEST_TEXT
    t.keyboard.press("Escape")
    t.click("#reset")
    t.click("#add")
    t.click('[data-mode="paste"]')
    t.fill("#body", TEST_TEXT.replace(" ", "   "))
    t.fill("#name", "Второй источник")
    t.click("#send")
    expect(t.locator(".entry.uploads").first).to_contain_text(
        "Уже в каталоге", timeout=15000
    )
    t.click('nav a[href="#missing"]')
    t.click("[data-fill]")
    t.click('[data-mode="pick"]')
    t.fill("#pickQuery", "Челябинск")
    t.locator(".pick").first.click()
    expect(t.locator(".empty h2")).to_contain_text("пропусков нет")
    t.select_option('[data-filter="resolved"]', "1")
    expect(t.locator(".entry.missing")).to_have_count(2)
    t.locator("[data-unlink]").first.click()
    expect(t.locator(".entry.missing")).to_have_count(1)
    t.click("#add")
    buf = io.BytesIO()
    with ZipFile(buf, "w") as z:
        z.writestr("Один.txt", "Первый текст из сборника.")
        z.writestr("Два.txt", "Второй текст из сборника.")
        z.writestr("Три.txt", TEST_TEXT)
    t.set_input_files(
        "#files",
        {"name": "Книги.zip", "mimeType": "application/zip", "buffer": buf.getvalue()},
    )
    t.click("#send")
    expect(t.locator(".entry.uploads").first).to_contain_text(
        "Новых · 2", timeout=15000
    )
    t.locator("[data-bundle]").first.click()
    expect(t.locator(".member")).to_have_count(3)
    t.locator("[data-inside]").first.click()
    expect(t.locator("article")).to_contain_text("Первый текст")
    t.click("#back")
    t.keyboard.press("Escape")
    t.click("#add")
    batch = folder / "Сборник"
    batch.mkdir()
    for k in ("Июнь", "Май"):
        (batch / (k + ".txt")).write_text("Наступил " + k, encoding="utf-8")
    t.set_input_files("#folder", str(batch))
    expect(t.locator("#send")).to_contain_text("2")
    t.click("#send")
    expect(t.locator(".entry.uploads")).to_have_count(5)
    expect(t.locator("#loadBadge")).to_be_hidden(timeout=15000)
    t.set_viewport_size({"width": 390, "height": 844})
    t.click('nav a[href="#catalog"]')
    expect(t.locator(".entry.catalog")).to_have_count(5)
    t.click("#mobileToggle")
    t.select_option('[data-filter="kind"]', "letter")
    expect(t.locator(".entry.catalog")).to_have_count(1)
    assert t.evaluate("document.documentElement.scrollWidth <= innerWidth")
    t.click(".entry.catalog")
    expect(t.locator("article")).to_have_text(TEST_TEXT)
    assert not failures, failures
    print(
        "Browser E2E passed. Desktop and mobile, uploads, gaps, filters, TXT, deduplication, ZIP, folder."
    )


def main():
    with tempfile.TemporaryDirectory() as root:
        env = {
            **os.environ,
            "SLOVNICA_HOME": root,
            "SLOVNICA_SPOOL": root + "/spool",
            "SLOVNICA_OBJECTS": "",
            "SLOVNICA_SOURCES": str(ROOT / "sources.json"),
            "SLOVNICA_WEB_PASSWORD": "",
            "SLOVNICA_WEB_ORIGIN": "",
            "SLOVNICA_WEB_CONTAINER": "0",
        }
        subprocess.run([SERVER, "-c", SEED], cwd=ROOT, env=env, check=True)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        p = subprocess.Popen(
            [SERVER, "-m", "slovnica", "web", "--port", str(port)], env=env, cwd=ROOT
        )
        try:
            for i in range(100):
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                        break
                except OSError:
                    time.sleep(0.1)
            with sync_playwright() as pw:
                browser = pw.chromium.launch(
                    executable_path=os.getenv("CHROMIUM_PATH") or None
                )
                tab = browser.new_page(
                    viewport={"width": 1366, "height": 850}, locale="ru-RU"
                )
                check(tab, Path(root), f"http://127.0.0.1:{port}/")
                browser.close()
        finally:
            p.terminate()
            p.wait(15)


if __name__ == "__main__":
    main()
