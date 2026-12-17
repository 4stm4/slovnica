"""Remote discovery. Only explicitly registered HTTPS origins are reachable."""

from __future__ import annotations
import ipaddress
import json
import os
import socket
import shutil
import time
import threading
from dataclasses import dataclass
from urllib.parse import quote, urljoin, urlsplit, urlencode
from urllib.request import (
    Request,
    HTTPRedirectHandler,
    build_opener,
    getproxies,
    proxy_bypass,
)
from urllib.error import HTTPError

from .formats import xml, suffix, MIME, MEDIA, SUFFIXES, FORMATS, PACKED


LIMIT = 16 * 1024 * 1024


@dataclass
class Result:
    data: bytes
    mime: str
    charset: str = ""
    url: str = ""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def registered(host, hosts):
    return bool(
        host
        and (
            host in hosts
            or ("*.archive.org" in hosts and host.endswith(".archive.org"))
        )
    )


def admitted(url, source):
    if url.startswith("magnet:?"):
        return source["adapter"] == "torrent" and any(
            i.get("url") == url for i in source.get("items", [])
        )
    parts = urlsplit(url)
    return (
        parts.scheme == "https"
        and registered(parts.hostname, source["hosts"])
        and parts.username is None
        and parts.port in (443, None)
    )


def validate(url, hosts):
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.port not in (443, None)
        or not registered(parts.hostname, hosts)
        or any(ord(ch) < 32 for ch in url)
        or "\\" in url
        or len(url) > 4096
    ):
        raise ValueError("Адрес вне зарегистрированного источника")
    if suffix(url) in MEDIA:
        raise ValueError("Медиафайл не загружается")
    if (
        parts.hostname.endswith((".local", ".localhost", ".internal"))
        or parts.hostname == "localhost"
    ):
        raise ValueError("Требуется публичный источник")
    try:
        address = ipaddress.ip_address(parts.hostname)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        raise ValueError("Непубличный IP")
    # With an explicit HTTPS proxy, name resolution and egress policy belong to that proxy.
    if getproxies().get("https") and not proxy_bypass(parts.hostname):
        return
    for rr in socket.getaddrinfo(parts.hostname, 443, type=socket.SOCK_STREAM):
        if not ipaddress.ip_address(rr[4][0]).is_global:
            raise ValueError("Сетевой адрес не предназначен для общедоступного хоста")


class HTTP:
    def __init__(self):
        self.loader = build_opener(NoRedirect())
        self.agent = os.environ.get(
            "SLOVNICA_UA",
            "SlovnicaCollector/0.6 (personal text catalog; Python urllib)",
        )
        self.lock = threading.Lock()
        self.next = {}

    def __call__(self, url, source, *, dest=None, fmt="auto", maximum=LIMIT):
        for _ in range(5):
            validate(url, source["hosts"])
            host = urlsplit(url).hostname
            with self.lock:
                time.sleep(max(0, self.next.get(host, 0) - time.monotonic()))
                self.next[host] = time.monotonic() + max(
                    1, float(source.get("interval", 2))
                )
            url = quote(url, safe=":/?&=%()!#$+,;@'-_~")
            req = Request(
                url, headers={"User-Agent": self.agent, "Accept-Encoding": "identity"}
            )
            try:
                response = self.loader.open(req, timeout=25)
            except HTTPError as exc:
                if exc.code in (301, 302, 303, 307, 308) and exc.headers.get(
                    "Location"
                ):
                    url = urljoin(url, exc.headers["Location"])
                    exc.close()
                    continue
                if exc.code in (429, 503):
                    t = exc.headers.get("Retry-After", "")
                    with self.lock:
                        self.next[host] = time.monotonic() + min(
                            int(t) if t.isdecimal() else 90, 3600
                        )
                exc.close()
                raise
            with response:
                h = response.headers
                mime = h.get_content_type().lower()
                if mime.startswith(("audio/", "video/", "image/")) or mime in (
                    "application/pdf",
                    "application/vnd.apple.mpegurl",
                ):
                    raise ValueError("Источник не вернул текст")
                if h.get("Content-Encoding", "identity") != "identity":
                    raise ValueError("Неожиданная кодировка транспорта")
                size = h.get("Content-Length")
                if dest is not None:
                    kind = (
                        fmt
                        if fmt != "auto"
                        else (SUFFIXES.get(suffix(url)) or MIME.get(mime))
                    )
                    if kind in PACKED:
                        if kind == "torrent":
                            maximum = min(maximum, LIMIT)
                        if size and int(size) > maximum:
                            raise ValueError("Превышен лимит размера контейнера")
                        written = 0
                        reserve = (
                            int(os.getenv("SLOVNICA_RESERVE_MIB", "256")) * 1024**2
                        )
                        with dest.open("xb") as out:
                            while block := response.read(1024**2):
                                written += len(block)
                                if written > maximum:
                                    raise ValueError(
                                        "Превышен лимит размера контейнера"
                                    )
                                if shutil.disk_usage(dest.parent).free < reserve + len(
                                    block
                                ):
                                    raise OSError("Недостаточно места")
                                out.write(block)
                        if size and written != int(size):
                            raise OSError("Неполный файл")
                        return Result(
                            b"", mime, h.get_content_charset() or "", response.geturl()
                        )
                if size and int(size) > LIMIT:
                    raise ValueError("Текст или ответ API больше 16 МиБ")
                body = response.read(LIMIT + 1)
                if len(body) > LIMIT or size and int(size) != len(body):
                    raise ValueError("Неполный или слишком большой ответ")
                return Result(
                    body, mime, h.get_content_charset() or "", response.geturl()
                )
        raise ValueError("Лишние перенаправления")


def wiki_page(base, title):
    return base + "/wiki/" + quote(title.replace(" ", "_"), safe="()/-_.~")


def wiki_items(net, source, limit, continuation=None, query=None):
    params = {"action": "query", "format": "json", "formatversion": 2, "maxlag": 5}
    if query is not None:
        if not query.strip() or len(query) > 250:
            raise ValueError("Укажите запрос до 250 символов")
        params.update(list="search", srsearch=query, srnamespace=0, srlimit=limit)
        field = "search"
    else:
        params.update(
            list="allpages", apnamespace=0, apfilterredir="nonredirects", aplimit=limit
        )
        field = "allpages"
    if continuation:
        params.update(continuation)
    base = "https://" + source["hosts"][0]
    data = json.loads(net(base + "/w/api.php?" + urlencode(params), source).data)
    if "error" in data:
        raise RuntimeError(str(data["error"].get("code", "Ошибка MediaWiki")))
    rows = []
    for obj in data["query"][field]:
        rows.append(
            dict(
                title=obj["title"],
                url=wiki_page(base, obj["title"]),
                format="wiki",
                meta={"page_id": obj["pageid"]},
            )
        )
    return rows, data.get("continue")


def feed_items(result, source):
    root = xml(result.data)

    def first(el, xpath, default=""):
        matches = el.xpath(xpath)
        return str(matches[0]).strip() if matches else default

    if source["adapter"] == "podcast":
        lang = first(
            root, '//*[local-name()="channel"]/*[local-name()="language"]/text()', "ru"
        )
        outputs = []
        for item in root.xpath('//*[local-name()="item"]'):
            title = first(item, './*[local-name()="title"]/text()', "Без названия")
            meta = {
                "episode": first(item, './*[local-name()="guid"]/text()') or title,
                "date": first(item, './*[local-name()="pubDate"]/text()'),
            }
            found = False
            for el in item.xpath('./*[local-name()="transcript"]'):
                link = el.get("url")
                language = el.get("language") or lang
                if not link or language.lower().split("-")[0] not in ("ru", "rus"):
                    continue
                fmt = SUFFIXES.get(suffix(link)) or MIME.get(
                    el.get("type", "").split(";")[0]
                )
                if not fmt or suffix(link) in MEDIA:
                    continue
                outputs.append(
                    dict(
                        url=urljoin(result.url, link),
                        title=title,
                        format=fmt,
                        meta={**meta, "language": language},
                        kind="transcript",
                    )
                )
                found = True
            if not found:
                outputs.append(
                    dict(title=title, url=result.url, meta=meta, skip="no_text")
                )
        return outputs, None
    rows = []
    for entry in root.xpath('//*[local-name()="entry"]'):
        title = first(entry, './*[local-name()="title"]/text()', "Без названия")
        author = first(
            entry, './*[local-name()="author"]/*[local-name()="name"]/text()'
        )
        for link in entry.xpath('./*[local-name()="link"][@href]'):
            if not link.get("rel", "").startswith(
                (
                    "http://opds-spec.org/acquisition",
                    "https://opds-spec.org/acquisition",
                )
            ):
                continue
            fmt = MIME.get(link.get("type", "").split(";")[0]) or SUFFIXES.get(
                suffix(link.get("href"))
            )
            if fmt and fmt not in ("segments", "wiki"):
                rows.append(
                    dict(
                        title=title,
                        url=urljoin(result.url, link.get("href")),
                        format=fmt,
                        meta={"author": author},
                        kind="book",
                    )
                )
    more = first(root, './*[local-name()="link"][@rel="next"]/@href')
    return rows, (urljoin(result.url, more) if more else None)


def page(net, source, marker, limit=20, query=None):
    adapter = source["adapter"]
    if adapter in ("wikisource", "mediawiki"):
        return wiki_items(net, source, limit, marker, query)
    if adapter == "internet_archive":
        from .discovery import archive_page

        return archive_page(net, source, marker, limit, query)
    if adapter == "wayback":
        from .discovery import wayback_page

        return wayback_page(net, source, marker, limit, query)
    if query is not None:
        raise ValueError(
            "Для поиска по лентам используйте локальный индекс после синхронизации"
        )
    if adapter == "torrent":
        rows = list(source.get("items", []))
        if source.get("rss"):
            feed = net(source["rss"], source)
            root = xml(feed.data)
            for entry in root.xpath('//*[local-name()="item" or local-name()="entry"]'):
                title = entry.xpath('string(./*[local-name()="title"])').strip()
                if not title:
                    continue
                links = entry.xpath(
                    './*[local-name()="enclosure" or local-name()="link"]'
                )
                for link in links:
                    href = (
                        link.get("url") or link.get("href") or (link.text or "").strip()
                    )
                    url = urljoin(feed.url or source["rss"], href)
                    if not admitted(url, source) or urlsplit(url).scheme != "https":
                        continue
                    if (
                        suffix(url) == ".torrent"
                        or link.get("type") == "application/x-bittorrent"
                    ):
                        rows.append(dict(title=title, url=url, format="torrent"))
                        break
        return rows, None
    if adapter == "list":
        return source["items"], None
    result = net(marker or source["url"], source)
    if adapter == "manifest":
        records = []
        for line in result.data.decode("utf-8-sig").splitlines():
            if not line.strip():
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                records.append({"invalid_line": line[:400]})
        return records, None
    if adapter in ("podcast", "opds"):
        return feed_items(result, source)
    raise ValueError("Неизвестный адаптер")


def describe(name, source, item):
    fmt = item.get("format", "auto")
    if fmt not in FORMATS | {"auto"}:
        raise ValueError("Неподдерживаемый формат")
    if not item.get("url") or not item.get("title", "").strip():
        raise ValueError("Не заданы название и URL")
    return dict(
        source=name,
        url=item["url"],
        title=item["title"].strip(),
        format=fmt,
        kind=item.get("kind", source.get("kind", "text")),
        meta=item.get("meta", {}),
        license=item.get("license", source.get("license", "unknown")),
        charset=item.get("charset", source.get("charset", "")),
        skip="no_text" if item.get("skip") == "no_text" else "",
    )
