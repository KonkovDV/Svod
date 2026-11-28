"""Регламенты из Confluence: страницы пространства превращаются в те же пункты, что и DOCX.

Контракт. Заказчик хранит регламенты в Atlassian Confluence без дополнительных модулей. Коннектор читает страницы
пространства через REST API (GET /rest/api/content, тело в формате хранения storage), превращает разметку в поток
абзацев и отдаёт его общему разборщику ingest.parse_items — разбор пунктов, нумерация и расшифровки одинаковы для
обоих источников. Паспорт документа берётся со страницы: номер версии и дата изменения — из истории страницы,
статус и подразделение — из меток (status-действует, unit-ИБ) либо из реестра config/registry.json по названию.
Ссылка на страницу попадает в источник ответа: сотрудник открывает регламент там, где привык.

Сеть нужна только этой команде загрузки; агент дальше работает с локальным индексом var/index.json.
Доступ — персональный токен (SVOD_CONFLUENCE_TOKEN, заголовок Bearer) или логин и пароль
(SVOD_CONFLUENCE_USER, SVOD_CONFLUENCE_PASS). Права на чтение — те же, что у технической учётной записи.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import time
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

from .ingest import glossary, parse_items

BLOCKS = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "div", "blockquote", "pre"}


class _Storage(HTMLParser):
    """Формат хранения Confluence (XHTML с макросами ac:*) → поток абзацев для ingest.parse_items."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items, self.buf, self.lists, self.table, self.row, self.cell = [], [], [], None, None, None
        self.skip = 0  # код и вложения в макросах — не текст регламента
        self.heading = False

    def handle_starttag(self, tag, attrs):
        if tag in ("ac:plain-text-body", "script", "style"):
            self.skip += 1
        elif tag in ("ol", "ul"):
            self._flush()
            self.lists.append([tag, 0])
        elif tag == "li":
            self._flush()
            if self.lists:
                self.lists[-1][1] += 1
        elif tag == "table":
            self._flush()
            self.table = []
        elif tag == "tr" and self.table is not None:
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.cell = []
        elif tag == "br":
            self.buf.append(" ")
        elif tag in BLOCKS:
            self._flush()
            self.heading = tag in ("h1", "h2", "h3")

    def handle_endtag(self, tag):
        if tag in ("ac:plain-text-body", "script", "style"):
            self.skip = max(0, self.skip - 1)
        elif tag in ("td", "th") and self.cell is not None:
            self.row.append(re.sub(r"\s+", " ", "".join(self.cell)).strip())
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.table.append(self.row)
            self.row = None
        elif tag == "table" and self.table is not None:
            self.items.append(("table", self.table))
            self.table = None
        elif tag in ("ol", "ul"):
            self._flush()
            if self.lists:
                self.lists.pop()
        elif tag in BLOCKS:
            self._flush()

    def handle_data(self, data):
        if self.skip:
            return
        (self.cell if self.cell is not None else self.buf).append(data)

    def _flush(self):
        text = re.sub(r"\s+", " ", "".join(self.buf)).strip()
        self.buf = []
        if not text:
            return
        label = lvl = None
        if self.lists:
            kind, n = self.lists[-1]
            label, lvl = ("•" if kind == "ul" else f"{n}."), str(len(self.lists) - 1)
        elif self.heading:
            label = "#"  # заголовок страницы: нужен, если в тексте нет номеров пунктов
        self.heading = False
        self.items.append(("p", text, label, lvl))

    def close(self):
        super().close()
        self._flush()
        return self.items


def storage_items(xhtml):
    p = _Storage()
    p.feed(xhtml or "")
    return _numbered(p.close())


def _numbered(items):
    """Страница без номеров «N.M.»: заголовки становятся разделами, абзацы под ними — пунктами по порядку.

    В вики регламент часто размечен заголовками, а не номерами. Чтобы ответ ссылался на конкретное место страницы,
    пункты нумеруются так, как читатель видит их на странице: «2.3» — третий абзац второго раздела.
    """
    from .ingest import RE_CLAUSE

    plain = [
        (i[0], i[1], None if i[0] == "p" and i[2] == "#" else i[2], i[3] if len(i) > 3 else None) if i[0] == "p" else i
        for i in items
    ]
    if any(i[0] == "p" and RE_CLAUSE.match(i[1]) for i in items):
        return plain  # номера пунктов уже в тексте — разбор как у DOCX
    out, sec, k = [], 0, 0
    for i in items:
        if i[0] == "p" and i[2] == "#":
            sec, k = sec + 1, 0
            out.append(("p", f"{sec}. {i[1]}", None, None))
        elif i[0] == "p" and i[2] is None and sec:
            k += 1
            out.append(("p", f"{sec}.{k}. {i[1]}", None, None))
        else:
            out.append(i)
    return out


def _get(url, headers):
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())


def _auth():
    token = os.environ.get("SVOD_CONFLUENCE_TOKEN")
    if token:
        return {"Authorization": "Bearer " + token}
    user, pw = os.environ.get("SVOD_CONFLUENCE_USER"), os.environ.get("SVOD_CONFLUENCE_PASS", "")
    if user:
        return {"Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()}
    return {}


def pages(base, space, limit=50):
    """Все текущие страницы пространства с телом, версией и метками (постранично, по limit)."""
    base, headers, start = base.rstrip("/"), {"Accept": "application/json", **_auth()}, 0
    while True:
        q = urllib.parse.urlencode(
            {
                "spaceKey": space,
                "type": "page",
                "status": "current",
                "expand": "body.storage,version,metadata.labels",
                "limit": limit,
                "start": start,
            }
        )
        data = _get(f"{base}/rest/api/content?{q}", headers)
        got = data.get("results") or []
        yield from got
        # Сервер может отдавать меньше запрошенного (у Confluence свой предел на страницу): идём по ссылке next
        if not got or not (data.get("_links") or {}).get("next"):
            return
        start += len(got)


def passport(page, registry, base):
    """Паспорт документа для страницы или None (страница не регламент или регламент не действует)."""
    labels = {x.get("name", "").lower() for x in ((page.get("metadata") or {}).get("labels") or {}).get("results", [])}
    title = page.get("title", "")
    doc = next((d for d in registry["documents"] if d["match"].lower() in title.lower()), None)
    # статус — из метки, иначе из паспорта в реестре (как у DOCX: в поиск идут только действующие)
    status = next(
        (x.split("-", 1)[1] for x in labels if x.startswith("status-")), (doc or {}).get("status", "действует")
    )
    unit = next((x.split("-", 1)[1].upper() for x in labels if x.startswith("unit-")), None)
    if doc is None and unit and unit in {u.upper() for u in registry["units"]}:
        unit = next(u for u in registry["units"] if u.upper() == unit)
        slug = re.sub(r"[^A-Za-z0-9]+", "-", page.get("id", "")).strip("-")
        doc = {"id": f"CF-{slug}", "title": title, "unit": unit, "process": "", "match": title}
    if doc is None or status != "действует":
        return None
    version = page.get("version") or {}
    webui = ((page.get("_links") or {}).get("webui")) or f"/pages/viewpage.action?pageId={page.get('id')}"
    return dict(
        doc,
        title=doc.get("title") or title,
        url=base.rstrip("/") + webui,
        version=version.get("number"),
        updated=version.get("when"),
        status=status,
        no_title_line=True,  # у страницы название — в заголовке, а не первым абзацем, как в DOCX
    )


def ingest_confluence(base, space, registry, out_path):
    """Загрузить пространство Confluence в индекс (как `svod ingest`). Вернуть (данные, отчёт о страницах)."""
    clauses, report, docs = [], [], []
    for page in pages(base, space):
        doc = passport(page, registry, base)
        if doc is None:
            report.append({"page": page.get("title"), "status": "пропущена: не регламент из реестра или не действует"})
            continue
        html = ((page.get("body") or {}).get("storage") or {}).get("value", "")
        found = parse_items(storage_items(html), doc)
        clauses += found
        docs.append({k: doc[k] for k in ("id", "title", "unit", "url", "version", "updated")})
        report.append({"page": page.get("title"), "status": f"пунктов: {len(found)}", "version": doc.get("version")})
    data = {
        "built": time.strftime("%Y-%m-%d %H:%M:%S"),
        "source": f"confluence:{space}",
        "documents": docs,
        "clauses": clauses,
        "glossary": glossary(clauses),
        "corpus_sha": hashlib.sha256("".join(c["sha"] for c in clauses).encode()).hexdigest()[:16],
    }
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
    return data, report
