"""DOCX -> пункты регламента. Только stdlib и без модели: разбор воспроизводим.

Что учтено (проверено на четырёх регламентах задачи):
- стилей заголовков нет: раздел узнаём по «N. Название», пункт — по «N.M. текст»;
- номера автосписков Word берём из numbering.xml, иначе «п. 21.1, подп. 3» не процитировать;
- маркеры, «a./b.» и абзацы «Важно:» остаются внутри своего пункта вместе с исключениями;
- таблицу читаем по столбцам: «Обязательно: ...», «При наличии: ...».
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
RE_CLAUSE = re.compile(r"^(\d{1,2}(?:\.\d{1,2}){1,3})\.?\s+(\S.*)$", re.S)
RE_SECTION = re.compile(r"^(\d{1,2})\.\s+(\S.*)$", re.S)
RE_FULL_ABBR = re.compile(r"((?:[А-Яа-яЁё\-]+\s+){0,6}[А-Яа-яЁё\-]+)\s+\(([A-ZА-ЯЁ]{2,6})\)")
RE_ABBR_FULL = re.compile(r"(?<![A-Za-zА-Яа-яЁё])([A-ZА-ЯЁ]{2,6})\s+\(([А-ЯЁ][а-яё\-]+(?:\s+[а-яё\-]+){0,6})\)")


def _text(el):
    out = []
    for x in el.iter():
        if x.tag == W + "t":
            out.append(x.text or "")
        elif x.tag in (W + "br", W + "tab", W + "p"):
            out.append(" ")
    return re.sub(r"\s+", " ", "".join(out)).strip()


def _numbering(z):
    """numId -> {уровень: (формат, старт)}."""
    try:
        root = ET.fromstring(z.read("word/numbering.xml"))
    except KeyError:
        return {}
    absn = {}
    for a in root.findall(W + "abstractNum"):
        lv = {}
        for level in a.findall(W + "lvl"):
            fmt, st = level.find(W + "numFmt"), level.find(W + "start")
            lv[level.get(W + "ilvl")] = (
                fmt.get(W + "val") if fmt is not None else "bullet",
                int(st.get(W + "val")) if st is not None else 1,
            )
        absn[a.get(W + "abstractNumId")] = lv
    return {
        n.get(W + "numId"): absn.get(n.find(W + "abstractNumId").get(W + "val"), {}) for n in root.findall(W + "num")
    }


def _label(p, nums, counters):
    pr = p.find(f"{W}pPr/{W}numPr")
    if pr is None:
        return None, None
    nid, lvl = pr.find(W + "numId"), pr.find(W + "ilvl")
    nid = nid.get(W + "val") if nid is not None else "0"
    lvl = lvl.get(W + "val") if lvl is not None else "0"
    fmt, start = nums.get(nid, {}).get(lvl, ("bullet", 1))
    if fmt == "bullet":
        return "•", lvl
    counters[(nid, lvl)] = counters.get((nid, lvl), start - 1) + 1
    return f"{counters[(nid, lvl)]}.", lvl


def _is_heading(text):
    return len(text) <= 90 and not text.rstrip().endswith((".", ";", ":", ","))


def _docx_items(path):
    """DOCX → поток элементов: ("p", текст, метка автонумерации, уровень) и ("table", строки)."""
    z = zipfile.ZipFile(path)
    nums = _numbering(z)
    body = ET.fromstring(z.read("word/document.xml")).find(W + "body")
    counters = {}
    for el in body:
        if el.tag == W + "tbl":
            yield ("table", [[_text(tc) for tc in tr.findall(W + "tc")] for tr in el.findall(W + "tr")])
        elif el.tag == W + "p":
            t = _text(el)
            if t:
                yield ("p", t, *_label(el, nums, counters))


def parse_docx(path, doc):
    return parse_items(_docx_items(path), doc)


def parse_items(items, doc):
    """Поток абзацев документа → пункты регламента. Общий для DOCX и страниц Confluence (confluence.py).

    Раздел узнаётся по «N. Название» с номерами подряд, пункт — по «N.M. текст»; нумерованный абзац под пунктом-заголовком
    становится подпунктом; маркированные абзацы, таблицы и «Важно:» остаются внутри своего пункта.
    """
    raw = []
    sec_no, sec_title, cur, head, title = "0", "", None, None, None

    def new(no, text, heading=False):
        nonlocal cur
        cur = {"no": no, "section": sec_no, "section_title": sec_title, "lines": [text], "heading": heading}
        raw.append(cur)

    def add(line):
        if cur is None:
            new(f"{sec_no}.0", line)
        else:
            cur["lines"].append(line)

    for item in items:
        if item[0] == "table":
            rows = item[1]
            for j in range(max((len(r) for r in rows), default=0)):
                col = [r[j] for r in rows if j < len(r) and r[j]]
                if col:
                    add(f"{col[0]}: " + " ".join(col[1:]) if len(col) > 1 else col[0])
            continue
        _, t, label, lvl = item
        if title is None and not doc.get("no_title_line"):
            title = t
            continue
        m, s = RE_CLAUSE.match(t), RE_SECTION.match(t)
        if s and not m and int(s.group(1)) == int(sec_no) + 1 and len(t) < 160:
            sec_no, sec_title, cur, head = s.group(1), s.group(2).strip(), None, None
        elif m:
            heading = _is_heading(m.group(2))
            new(m.group(1), m.group(2).strip(), heading)
            head = m.group(1) if heading else None
        elif label and label != "•" and lvl == "0" and head:
            new(f"{head}/{label[:-1]}", t)  # нумерованный подпункт под заголовком
        else:
            add(f"{label} {t}" if label else t)

    by_no = {c["no"]: c for c in raw}
    out = []
    for c in raw:
        no = c["no"]
        parent = no.rsplit("/", 1)[0] if "/" in no else ".".join(no.split(".")[:-1])
        crumb = [doc["title"], f"{c['section']}. {c['section_title']}"]
        if parent in by_no and parent != no and (by_no[parent]["heading"] or len(by_no[parent]["lines"][0]) <= 120):
            crumb.append(by_no[parent]["lines"][0].rstrip(":"))  # «5.1. Назначение ГИП:» — контекст для 5.1.2
        if "/" in no:
            ref = "п. {}, подп. {}".format(*no.split("/"))
        elif no.endswith(".0"):
            ref = f"разд. {c['section']} (вводный абзац)"
        else:
            ref = f"п. {no}"
        text = "\n".join(c["lines"])
        out.append(
            {
                "id": f"{doc['id']}#{no}",
                "doc": doc["id"],
                "doc_title": doc["title"],
                "unit": doc["unit"],
                "process": doc.get("process", ""),
                "no": no,
                "ref": ref,
                "section": c["section"],
                "section_title": c["section_title"],
                "crumb": " › ".join(crumb),
                "text": text,
                "sha": hashlib.sha256(text.encode()).hexdigest()[:16],
            }
        )
    return out


def _fits(ws, abbr):
    """Буквы сокращения идут по порядку: первая буква каждого слова (союзы и предлоги можно пропустить),
    у составного слова — ещё и буквы внутри: «расчёта трудоЗатрат» — РТЗ, «Аккаунт-менеджер» — АМ."""
    a = abbr.lower()

    def go(k, i):
        if k == len(ws):
            return i == len(a)
        w = ws[k].lower()
        if len(w) <= 2 and go(k + 1, i):
            return True
        if i < len(a) and w[0] == a[i]:
            if go(k + 1, i + 1):
                return True
            j = i + 1
            for ch in w[1:]:
                if j < len(a) and ch == a[j]:
                    j += 1
                    if go(k + 1, j):
                        return True
        return False

    return go(0, 0)


def _full_form(before, abbr):
    """Из слов перед «(АББР)» выбрать расшифровку: по буквам сокращения, для латинских — от последнего слова с заглавной."""
    ws = before.split()
    for k in range(1, len(ws) + 1):
        if _fits(ws[-k:], abbr):
            return " ".join(ws[-k:])
    # русское сокращение обязано сложиться из букв слов: «Руководителю отдела (ДИВ)» — не расшифровка
    if not abbr.isascii():
        return None
    caps = [i for i, w in enumerate(ws) if w[0].isupper()]
    return " ".join(ws[caps[-1] :]) if caps and len(ws) - caps[-1] <= 4 else None


_OBLIQUE = (
    "ого",
    "его",
    "ому",
    "ему",
    "ыми",
    "ими",
    "ым",
    "им",
    "ых",
    "их",
    "ой",
    "ей",
    "ую",
    "юю",
    "ом",
    "ем",
    "ам",
    "ям",
    "ах",
    "ях",
    "ов",
    "ев",
    "у",
    "ю",
)
_NOMINAL = ("ый", "ий", "ая", "яя", "ое", "ее", "ые", "ие")


def _case(word, first=True):
    """Насколько слово похоже на именительный падеж (без морфологического словаря — по окончанию)."""
    w = word.lower()
    if not first and w.endswith(("ий", "ей", "ов", "ев")):  # «соглашений», «испытаний» — родительный множественного
        return -1
    if w.endswith(_NOMINAL):
        return 2
    if w.endswith(_OBLIQUE):
        return -2
    return 2 if w[-1] in "бвгджзклмнпрстфхцчшщь" else 1 if w[-1] in "аяое" else 0


def _score(phrase):
    ws = phrase.split()
    return _case(ws[0]) + 0.5 * (_case(ws[1], False) if len(ws) > 1 else 0)


def _phrases(clauses):
    """Словосочетания регламентов по основам слов: в каком виде расшифровка встречается в самих документах."""
    from collections import Counter

    from .search import stem

    key = lambda w: tuple(stem(p) for p in w.lower().split("-") if p)
    out = {}
    for c in clauses:
        ws = re.findall(r"[A-Za-zА-Яа-яЁё][A-Za-zА-Яа-яЁё\-]*", c["text"] + " . " + c["section_title"])
        ks = [key(w) for w in ws]
        for n in range(1, 6):
            for i in range(len(ws) - n + 1):
                out.setdefault(tuple(ks[i : i + n]), Counter())[" ".join(ws[i : i + n])] += 1
    return out, key


def _nominal(full, phrases, key):
    """«Руководителя проекта» -> «Руководитель проекта»: именительный падеж берём из самих регламентов, если он там есть."""
    cand = phrases.get(tuple(key(w) for w in full.split()), {})
    best = max(cand, key=lambda p: (_score(p), cand[p]), default=full)
    return best if _score(best) > _score(full) and _case(best.split()[0]) >= 1 else full


def glossary(clauses):
    """Расшифровки берём только из текста регламентов: «Полное название (АББР)» и «АББР (Полное название)»."""
    seen, out, sections = set(), [], set()
    phrases, stems = _phrases(clauses)
    for c in clauses:
        text = c["text"]
        if (
            c["doc"],
            c["section"],
        ) not in sections:  # заголовок раздела тоже вводит сокращения: «…расчёта трудозатрат (РТЗ)»
            sections.add((c["doc"], c["section"]))
            text = c["section_title"] + ". " + text
        pairs = [(m.group(2), _full_form(m.group(1), m.group(2))) for m in RE_FULL_ABBR.finditer(text)]
        pairs += [(m.group(1), m.group(2)) for m in RE_ABBR_FULL.finditer(text)]
        for abbr, full in pairs:
            if not full:
                continue
            full = _nominal(full.strip(), phrases, stems)
            key = (abbr, full.lower(), c["doc"])
            if key not in seen:
                seen.add(key)
                # False — в регламенте, похоже, только косвенный падеж
                out.append(
                    {
                        "abbr": abbr,
                        "full": full.strip(),
                        "clause": c["id"],
                        "unit": c["unit"],
                        "exact": _case(full.split()[0]) >= 2,
                    }
                )
    return out


def ingest(folder, registry, out_path):
    files = {unicodedata.normalize("NFC", p.name): p for p in Path(folder).glob("*.docx")}
    clauses, missing = [], []
    for doc in registry["documents"]:
        if doc.get("status", "действует") != "действует":  # в поиск идут только действующие редакции
            continue
        hit = [p for name, p in files.items() if doc["match"].lower() in name.lower()]
        if not hit:
            missing.append(doc["match"])
            continue
        clauses += parse_docx(hit[0], doc)
    data = {
        "built": time.strftime("%Y-%m-%d %H:%M:%S"),
        "clauses": clauses,
        "glossary": glossary(clauses),
        "corpus_sha": hashlib.sha256("".join(c["sha"] for c in clauses).encode()).hexdigest()[:16],
    }
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
    return data, missing
