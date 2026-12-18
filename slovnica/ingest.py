"""Route local, HTTPS and approved BitTorrent payloads to one catalog."""

import hashlib
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from urllib.request import url2pathname

from .bundles import Bundle, filename, kind, hashfile, maximum
from .formats import MIME, PACKED, extract, digest
from .network import HTTP, LIMIT, admitted


def ingest(catalog, item, source, lease):
    url = item["url"]
    name = filename(url)
    local = source.get("adapter") == "_local" and item["source"] == "_local"
    web = (
        source.get("adapter") == "_upload"
        and item["source"] == "_upload"
        and source.get("allowed") == url
    )
    magnet = url.startswith("magnet:?")
    if local and source.get("allowed") != url:
        raise ValueError("Локальный файл не выбран")
    if not local and not web and not admitted(url, source):
        raise ValueError("Источник отключён или изменён")
    folder = Path(os.getenv("SLOVNICA_SPOOL", catalog.store.home / "spool")).resolve()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    fmt = item["format"]
    if fmt == "auto":
        fmt = "torrent" if magnet else (kind(name) or "auto")
    with TemporaryDirectory(dir=folder) as d:
        work = Path(d)
        payload = work / "download"
        mime = ""
        charset = item["charset"]
        data = None
        if magnet:
            if fmt != "torrent":
                raise ValueError("Ожидается формат torrent")
            name = "magnet"
            payload = None
        elif web:
            payload = source["path"]
            if (
                payload.is_symlink()
                or not payload.is_file()
                or hashfile(payload) != urlsplit(url).hostname
            ):
                raise ValueError("Загрузка неполная. Отправьте файл заново")
        elif local:
            payload = Path(url2pathname(urlsplit(url).path))
            if not payload.is_file():
                raise ValueError("Нет локального файла")
        else:
            if isinstance(catalog.net, HTTP):
                res = catalog.net(url, source, dest=payload, fmt=fmt, maximum=maximum())
            else:
                res = catalog.net(url, source)
            mime = res.mime
            charset = charset or res.charset
            if res.url:
                item["meta"] = {**item["meta"], "retrieved_url": res.url}
                if fmt == "auto" and kind(filename(res.url)):
                    name = filename(res.url)
                    fmt = kind(name)
            if fmt == "auto":
                fmt = MIME.get(mime, "auto")
            if not payload.exists():
                if fmt in PACKED:
                    payload.write_bytes(res.data)
                else:
                    data = res.data
        if source["adapter"] == "internet_archive" and (
            expected := item["meta"].get("ia_sha1")
        ):
            actual = (
                hashfile(payload, "sha1")
                if data is None
                else hashlib.sha1(data).hexdigest()
            )
            if actual != expected:
                raise OSError("Не совпал SHA-1 файла Internet Archive")
        if fmt in PACKED:
            if (
                fmt == "torrent"
                and not local
                and source["adapter"] != "torrent"
                and not (
                    source["adapter"] == "internet_archive"
                    and source.get("transport") == "torrent"
                    and urlsplit(url).path.endswith("_archive.torrent")
                )
            ):
                raise ValueError(
                    "BitTorrent доступен только через явно заданный источник torrent"
                )
            if payload and payload.stat().st_size > (
                LIMIT if fmt == "torrent" else maximum()
            ):
                raise ValueError("Слишком большой контейнер")
            if fmt == "archive" and not kind(name) and mime == "application/gzip":
                name += ".gz"
            return Bundle(catalog, item, lease, work).run(payload, name, fmt)
        if data is None:
            if payload.stat().st_size > LIMIT:
                raise ValueError("Превышен размер одиночного текста")
            data = payload.read_bytes()
        body, fmt = extract(data, url, mime, fmt, charset)
        return catalog.store.put(body, item, digest(data), fmt, lease=lease)
