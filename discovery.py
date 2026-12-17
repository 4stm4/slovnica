"""Internet Archive item selection and dated Wayback captures."""

import json
import re
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit

from .formats import suffix, SUFFIXES, MEDIA

IA = "https://archive.org/"
WB = "https://web.archive.org/"
ID = re.compile(r"[\w.-]{1,150}", re.ASCII)


def field(value):
    return " / ".join(map(str, value)) if isinstance(value, list) else str(value or "")


def pick_file(net, source, identifier):
    if not ID.fullmatch(identifier) or identifier in {".", ".."}:
        return None
    data = json.loads(net(IA + "metadata/" + identifier, source).data)
    meta = data.get("metadata", {})
    if (
        data.get("is_dark")
        or field(meta.get("access-restricted-item")).lower() == "true"
    ):
        return None
    options = []
    for obj in data.get("files", []):
        name = obj.get("name", "")
        fmt = SUFFIXES.get(suffix(name))
        if source.get("transport") == "torrent":
            if name == identifier + "_archive.torrent" and field(
                obj.get("private")
            ).lower() not in {"1", "true"}:
                options.append((0, name, obj))
            continue
        if (
            not name
            or not fmt
            or fmt in {"torrent", "segments", "warc", "webarchive"}
            or field(obj.get("private")).lower() in {"1", "true"}
            or any(
                x in name.lower()
                for x in (
                    "_files.xml",
                    "_meta.",
                    "_reviews.",
                    "_logs.",
                    "_meta_",
                    "_scandata.",
                    "encrypted",
                    ".lcp.",
                    "_marc.",
                    "_archive.torrent",
                    "_searchtext.",
                    "_abbyy.",
                )
            )
            or any(x in {"", ".", ".."} for x in name.split("/"))
            or "\\" in name
        ):
            continue
        if fmt == "archive" and name.lower().endswith(
            (
                "_jp2.zip",
                "_tif.zip",
                "_jp2.tar",
                "_images.zip",
                "_hocr_pageindex.json.gz",
                "_hocr_searchtext.txt.gz",
            )
        ):
            continue
        rank = {"fb2": 0, "epub": 1, "txt": 2, "html": 4, "tei": 4, "archive": 6}.get(
            fmt, 5
        )
        if name.endswith("_djvu.txt"):
            rank = 3
        if name.endswith(".fb2.zip"):
            rank = 0
        options.append((rank, name, obj))
    if not options:
        return None
    _, name, obj = min(options, key=lambda x: x[:2])
    info = dict(
        identifier=identifier,
        filename=name,
        author=field(meta.get("creator")),
        year=field(meta.get("date")),
        language=field(meta.get("language")),
    )
    if re.fullmatch("[a-fA-F0-9]{40}", str(obj.get("sha1", ""))):
        info["ia_sha1"] = obj["sha1"].lower()
    return dict(
        url=IA + "download/" + identifier + "/" + quote(name),
        title=field(meta.get("title")) or identifier,
        license=field(meta.get("licenseurl") or meta.get("rights")) or "unknown",
        meta=info,
    )


def archive_page(net, source, marker, limit, query):
    if query and query.startswith("id:"):
        obj = pick_file(net, source, query[3:].strip())
        return ([obj] if obj else []), None
    if query is not None and (not query.strip() or len(query) > 250):
        raise ValueError("Укажите запрос до 250 символов")
    base = source.get("filter", "mediatype:texts AND language:rus")
    terms = re.findall(r"[\w]+", query or "")
    if query is not None and not terms:
        raise ValueError("Укажите слова для поиска")
    # Keep operators and arbitrary Solr fields out of model-generated requests.
    expr = " AND ".join([f'"{w}"' for w in terms] + [f"({base})"])
    start = int(marker or 0)
    params = {
        "q": expr,
        "fl[]": "identifier",
        "sort[]": "identifier asc",
        "rows": limit,
        "start": start,
        "output": "json",
    }
    if query:
        params.pop("sort[]")
    response = json.loads(
        net(IA + "advancedsearch.php?" + urlencode(params), source).data
    )["response"]
    rows = []
    for doc in response["docs"][:limit]:
        try:
            candidate = pick_file(net, source, doc["identifier"])
        except HTTPError as error:
            if error.code not in (403, 404, 410):
                raise
            continue
        if candidate:
            rows.append(candidate)
    count = len(response["docs"][:limit])
    return rows, (
        start + count if count and start + count < int(response["numFound"]) else None
    )


def web_url(value):
    p = urlsplit(value)
    return (
        p.scheme in {"http", "https"}
        and p.hostname
        and p.username is None
        and p.port in (None, 80, 443)
        and len(value) < 3000
        and not any(ord(c) <= 32 or c in "\\#*" for c in value)
        and suffix(value) not in MEDIA
    )


def captures(net, source, url, limit, at=None, title=None):
    if not web_url(url):
        raise ValueError("Wayback ожидает полный HTTP(S) URL страницы без фрагмента")
    if at and not re.fullmatch(r"\d{4,14}", at):
        raise ValueError("Дата Wayback должна содержать от 4 до 14 цифр")
    records = []
    if not at:
        params = [
            ("url", url),
            ("output", "json"),
            ("fl", "timestamp,original,mimetype,statuscode,digest"),
            ("filter", "statuscode:200"),
            ("collapse", "digest"),
            ("limit", -limit),
        ]
        try:
            payload = json.loads(
                net(WB + "cdx/search/cdx?" + urlencode(params), source).data
            )
            if payload:
                if not isinstance(payload, list) or not isinstance(payload[0], list):
                    raise ValueError("Неожиданный ответ CDX")
                records = [dict(zip(payload[0], r)) for r in reversed(payload[1:])]
        except (OSError, ValueError):
            records = []
    if not records:
        params = {"url": url}
        if at:
            params["timestamp"] = at
        closest = (
            json.loads(net(IA + "wayback/available?" + urlencode(params), source).data)
            .get("archived_snapshots", {})
            .get("closest", {})
        )
        if closest.get("available") and str(closest.get("status")) == "200":
            stamp = closest.get("timestamp", "")
            actual = closest.get("url", "").partition("/web/" + stamp + "/")[2]
            records = [
                {"timestamp": stamp, "original": actual or url, "statuscode": "200"}
            ]
    result = []
    seen = set()
    for rec in records:
        original = rec.get("original", "")
        stamp = rec.get("timestamp", "")
        key = rec.get("digest") or stamp
        if (
            not re.fullmatch(r"\d{14}", stamp)
            or not web_url(original)
            or str(rec.get("statuscode")) != "200"
            or key in seen
            or rec.get("mimetype", "").startswith(
                ("audio/", "video/", "image/", "application/pdf")
            )
        ):
            continue
        seen.add(key)
        meta = {
            "original": original,
            "timestamp": stamp,
            "requested_url": url,
            "cdx_digest": rec.get("digest", ""),
        }
        result.append(
            dict(
                title=f"{title or original} [{stamp}]",
                url=f"{WB}web/{stamp}id_/{original}",
                meta=meta,
            )
        )
    return result[:limit]


def wayback_page(net, source, marker, limit, query):
    if query is not None:
        return captures(
            net, source, query.strip(), limit, source.get("timestamp")
        ), None
    seeds = source.get("pages", [])
    index = int(marker or 0)
    rows = []
    for obj in seeds[index : index + limit]:
        rows.extend(
            captures(net, source, obj["url"], 1, obj.get("timestamp"), obj.get("title"))
        )
    return rows, (index + limit if index + limit < len(seeds) else None)
