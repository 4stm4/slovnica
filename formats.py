"""Conservative text extractors. No external XML entities, scripts or media."""

from __future__ import annotations

import hashlib
import html as markup
import json
import re
import unicodedata
from urllib.parse import urlsplit
from pathlib import PurePosixPath
from lxml import etree, html

CONTAINERS = {
    ".zip",
    ".rar",
    ".7z",
    ".tar",
    ".tgz",
    ".txz",
    ".tbz",
    ".tbz2",
    ".tzst",
    ".gz",
    ".bz2",
    ".xz",
    ".zst",
}
PACKED = {"archive", "epub", "torrent", "webarchive", "warc"}
SUFFIXES = {
    **dict.fromkeys(CONTAINERS, "archive"),
    ".xhtml": "html",
    ".epub": "epub",
    ".torrent": "torrent",
    ".webarchive": "webarchive",
    ".warc": "warc",
    ".txt": "txt",
    ".md": "txt",
    ".srt": "srt",
    ".vtt": "vtt",
    ".ass": "ass",
    ".ssa": "ass",
    ".ttml": "ttml",
    ".dfxp": "ttml",
    ".html": "html",
    ".htm": "html",
    ".fb2": "fb2",
    ".tei": "tei",
    ".json": "segments",
}
MIME = {
    "application/epub+zip": "epub",
    "application/x-bittorrent": "torrent",
    "application/zip": "archive",
    "application/x-7z-compressed": "archive",
    "application/x-rar-compressed": "archive",
    "application/vnd.rar": "archive",
    "application/x-tar": "archive",
    "application/gzip": "archive",
    "application/warc": "warc",
    "text/plain": "txt",
    "text/markdown": "txt",
    "text/vtt": "vtt",
    "application/x-subrip": "srt",
    "text/srt": "srt",
    "application/ttml+xml": "ttml",
    "application/tei+xml": "tei",
    "application/x-fictionbook+xml": "fb2",
    "application/json": "segments",
    "text/html": "html",
    "application/xhtml+xml": "html",
}
MEDIA = {
    ".mp3",
    ".mp4",
    ".m4a",
    ".m4v",
    ".mpg",
    ".mov",
    ".mp2",
    ".avi",
    ".webm",
    ".mkv",
    ".flac",
    ".ogg",
    ".oga",
    ".ogv",
    ".opus",
    ".wmv",
    ".aac",
    ".wav",
    ".wma",
    ".ts",
    ".m3u8",
}
FORMATS = set(SUFFIXES.values()) | {"wiki"}


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def normalized(body: str) -> str:
    # Treat separator runs as layout. Preserve case, е/ё, accents, dates and signs.
    return " ".join(unicodedata.normalize("NFC", body).split())


def text_id(text: str) -> str:
    return digest(normalized(text).encode())


def suffix(url):
    return PurePosixPath(urlsplit(url).path).suffix.lower()


def plain(data: bytes, charset=""):
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        enc = "utf-16"
    elif charset.lower() in {
        "cp1251",
        "windows-1251",
        "koi8-r",
        "koi8-u",
        "iso-8859-5",
    }:
        enc = charset
    else:
        enc = "utf-8-sig"
    if (
        data.startswith(
            (
                b"ID3",
                b"RIFF",
                b"OggS",
                b"fLaC",
                b"PK\x03\x04",
                b"%PDF",
                b"\x1aE\xdf\xa3",
            )
        )
        or data[4:8] == b"ftyp"
    ):
        raise ValueError("Ожидался текст, получен двоичный файл")
    text = data.decode(enc)
    if re.search(r"[\x00-\x08\x0b\x0e-\x1f]", text):
        raise ValueError("Недопустимый двоичный контент")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def xml(data):
    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        huge_tree=False,
        remove_comments=True,
    )
    el = etree.fromstring(data, parser=parser)
    if el.getroottree().docinfo.doctype:
        raise ValueError("Форматы с DTD не поддерживаются")
    return el


def captions(text, fmt):
    if fmt == "ass":
        width = 10
        for line in text.splitlines():
            if line.lower().startswith("format:") and line.lower().endswith("text"):
                width = line.count(",") + 1
            if line.lower().startswith("dialogue:"):
                fields = line.split(",", width - 1)
                if len(fields) == width:
                    yield (
                        re.sub(r"\{\\[^}]*\}", "", fields[-1])
                        .replace("\\N", "\n")
                        .replace("\\n", "\n")
                        .replace("\\h", " ")
                        .strip()
                    )
        return
    for chunk in re.split(r"\n[ \t]*\n", text.strip()):
        lines = chunk.splitlines()
        if not lines or re.match(r"^(NOTE|STYLE|REGION)(\s|$)", lines[0]):
            continue
        for j, line in enumerate(lines):
            if re.search(r"\d+:\d\d[.,]\d{1,3}\s*-->\s*\d+:\d\d", line):
                payload = "\n".join(lines[j + 1 :])
                payload = re.sub(
                    r"</?(?:i|b|u|c|v|lang|ruby|rt|font|span)(?:[.\s][^>]*)?>|<\d[\d:.]+>",
                    "",
                    payload,
                    flags=re.I,
                )
                yield markup.unescape(payload).strip()
                break


def html_text(source: str, wiki: bool):
    doc = html.fromstring(source, parser=html.HTMLParser(no_network=True))
    path = (
        '//*[contains(concat(" ", normalize-space(@class), " "), " mw-parser-output ")]'
    )
    roots = doc.xpath(path if wiki else "//article | //main")
    if not roots:
        if wiki:
            raise ValueError("Страница MediaWiki без основного текста")
        roots = doc.xpath("//body") or [doc]
    main = max(roots, key=lambda el: len(el.text_content()))
    if wiki and (
        doc.xpath('//*[@id="disambigbox" or @id="disambig" or @id="disambiguation"]')
        or not main.xpath(
            './/p[normalize-space()] | .//pre | .//*[contains(@class,"poem")]'
        )
    ):
        raise ValueError("Страница без выделенного текста произведения")
    for el in list(main.iterdescendants()):
        if not isinstance(el.tag, str):
            continue
        classes = set((el.get("class") or "").split())
        if (
            el.tag
            in {
                "nav",
                "script",
                "noscript",
                "style",
                "form",
                "footer",
                "header",
                "aside",
                "svg",
                "audio",
                "video",
                "iframe",
                "button",
            }
            or classes
            & {
                "ws-noexport",
                "mw-editsection",
                "noprint",
                "metadata",
                "reference",
                "references",
                "navbox",
                "infobox",
                "mw-cite-backlink",
                "licenseContainer",
                "toc",
                "pagenum",
                "ws-pagenum",
            }
            or el.get("hidden") is not None
        ):
            el.drop_tree()
    for br in main.xpath(".//br"):
        br.tail = "\n" + (br.tail or "").lstrip("\r\n")
        br.drop_tag()
    for el in main.xpath(
        ".//p | .//h2 | .//h3 | .//h4 | .//li | .//pre | .//tr | .//blockquote"
    ):
        el.tail = "\n\n" + (el.tail or "").lstrip("\n")
    txt = main.text_content()
    return re.sub(
        r"\n{3,}", "\n\n", "\n".join(x.strip() for x in txt.splitlines())
    ).strip()


def extract(data, url, mime, fmt="auto", charset=""):
    if (
        not data
        or mime.startswith(("video/", "audio/", "image/"))
        or suffix(url) in MEDIA
    ):
        raise ValueError("Пустой документ или медиа")
    if fmt == "auto":
        fmt = SUFFIXES.get(suffix(url)) or MIME.get(mime)
    if fmt not in FORMATS - PACKED:
        raise ValueError("Неизвестный текстовый формат")
    if mime in ("text/html", "application/xhtml+xml") and fmt not in ("wiki", "html"):
        raise ValueError("Вместо документа получена HTML-страница")
    if fmt in {"ttml", "fb2", "tei"}:
        root = xml(data)
        nodes = root.xpath(
            "//*[local-name()='body']//*[local-name()='p' or local-name()='v' or local-name()='l' or local-name()='head']"
        )
        for br in root.xpath("//*[local-name()='br']"):
            br.tail = "\n" + (br.tail or "")
        result = ("\n" if fmt == "ttml" else "\n\n").join(
            "".join(n.itertext()).strip() for n in nodes
        )
    else:
        body = plain(data, charset)
        if fmt in {"html", "wiki"}:
            result = html_text(body, fmt == "wiki")
        elif fmt in {"srt", "vtt", "ass"}:
            result = "\n".join(line for line in captions(body, fmt) if line)
        elif fmt == "segments":
            obj = json.loads(body)
            if not isinstance(obj, dict) or not isinstance(obj.get("segments"), list):
                raise ValueError("Ожидалась расшифровка segments[]")
            result = "\n".join(
                s["body"] if "body" in s else s["text"] for s in obj["segments"]
            )
        else:
            if re.match(r"\s*(?:<!doctype html|<html[\s>])", body, re.I):
                raise ValueError("HTML вместо текста")
            result = body
    result = result.strip()
    if not result or not re.search("[А-Яа-яЁёІіѣѢѳѲѵѴ]", result):
        raise ValueError("Нет кириллического текста")
    return result, fmt
