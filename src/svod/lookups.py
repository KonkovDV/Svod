"""Справочные ответы: расшифровка сокращения, поиск самого регламента, обзор роли, обзор процесса.

Контракт. Эти ответы не требуют решения «какой пункт отвечает»: они собирают то, что в регламентах уже названо, —
расшифровки, заголовки разделов, предложения, где роль отвечает за шаг. Модель здесь не участвует, каждый
элемент ответа несёт свой источник. По словам заказчика, найти сам регламент — самая частая просьба сотрудников,
а вопрос «что должен в проекте делать руководитель проекта?» — его собственный пример вопроса без контекста.
"""

from __future__ import annotations

import re

from . import rules
from .search import list_after, split_parts, tokens


class Lookups:
    """Часть агента: ответы без поиска по пунктам. Использует self.ix, self.docs, self.units, self.name, self._cit."""

    def _glossary(self, term, allowed=None):
        seen, lines, cits = set(), [], []
        for g in self.ix.glossary:
            key = frozenset(tokens(g["full"]))
            c = self.ix.by_id.get(g.get("clause") or "")
            if (
                g["abbr"].lower() != term.lower()
                or key in seen
                or (c and allowed is not None and c["doc"] not in allowed)
            ):
                continue
            seen.add(key)
            # именительного падежа в регламенте нет — приводим расшифровку так, как она написана, а не склоняем сами
            full = g["full"] if g.get("exact", True) else f"в тексте регламента: «{g['full']} ({g['abbr']})»"
            note = f"; {g['note']}" if g.get("note") else ""
            lines.append(
                f"{g['abbr']} — {full} ({c['doc_title']}, {c['ref']})"
                if c
                else f"{g['abbr']} — {g['full']} ({g.get('source', 'глоссарий')}{note})"
            )
            if c:
                cits.append(self._cit(c))
        if not lines:
            return None
        lead = "В регламентах встречаются разные расшифровки:\n" if len(lines) > 1 else ""
        return {"decision": "answer", "text": lead + "\n".join(lines), "citations": cits, "mode": "glossary"}

    def _documents(self, question, unit, allowed, tr):
        """«Где найти регламент?» — документ, подразделение, раздел и ссылка."""
        topic = rules.RE_DOC.sub(" ", self._content(question))
        topic = re.sub(
            r"(?<![а-яё])(регламент\w*|документ\w*|где|найти|ссылк\w*|какой|каком|есть)(?![а-яё])", " ", topic
        )
        qt = set(tokens(topic))
        docs = [d for d in self.docs if (not unit or d["unit"] == unit) and (allowed is None or d["id"] in allowed)]
        tr.append("Запрос на поиск регламента → показываю документы и разделы, а не правило")
        tail = "\n\nНажмите на источник — откроется регламент. Или задайте вопрос по существу — отвечу по пункту."
        scored = sorted(
            ((len(qt & set(tokens(d["title"] + " " + d.get("process", "")))), d) for d in docs), key=lambda x: -x[0]
        )
        by_title = [d for n, d in scored if n and n == scored[0][0]]  # только документы с лучшим совпадением названия
        if not qt or by_title:  # тема совпала с названием или процессом документа — показываем документы
            show = by_title or docs
            first = [next((c for c in self.ix.clauses if c["doc"] == d["id"]), None) for d in show]
            lines = [
                f"{i}. «{d['title']}» — {self.name(d['unit'])}; процесс: {d.get('process') or 'не указан'}"
                + (f"\n   {d['url']}" if d.get("url") else "")
                for i, d in enumerate(show, 1)
            ]
            return {
                "decision": "answer",
                "mode": "documents",
                "question": question,
                "citations": [self._cit(c) for c in first if c],
                "text": ("Регламенты по теме:\n" if by_title else "Регламенты в базе агента:\n")
                + "\n".join(lines)
                + tail,
            }
        _, res = self.ix.search(topic, k=None, docs=allowed)
        best = {}
        for u, r in res.items():
            for h in r:
                if (not unit or u == unit) and (h.clause["doc"] not in best or h.lex > best[h.clause["doc"]].lex):
                    best[h.clause["doc"]] = h
        hits = sorted(best.values(), key=lambda h: -h.lex)[:3]
        if not hits:
            lines = [f"{i}. «{d['title']}» — {self.name(d['unit'])}" for i, d in enumerate(docs, 1)]
            return {
                "decision": "answer",
                "mode": "documents",
                "question": question,
                "text": "По этой теме раздела не нашёл. Регламенты в базе агента:\n" + "\n".join(lines),
            }
        lines = [
            f"{i}. «{h.clause['doc_title']}» ({self.name(h.clause['unit'])}) — раздел {h.clause['section']}. "
            f"{h.clause['section_title']}, {h.clause['ref']}"
            for i, h in enumerate(hits, 1)
        ]
        return {
            "decision": "answer",
            "mode": "documents",
            "question": question,
            "citations": [self._cit(h.clause) for h in hits],
            "text": "Об этом написано здесь:\n" + "\n".join(lines) + tail,
        }

    # --- обзор роли
    def _role_asked(self, question):
        """Вопрос о роли целиком («за что отвечает РП», «что делает архитектор») → (название, шаблон роли) или None.

        Вопрос с подробностями («что должен сделать РП после подписания договора») обзором не считаем: на него
        отвечает конкретный пункт.
        """
        text = self.ix.canon(question)
        low = rules.norm(text)
        if not rules.RE_OVERVIEW.search(low):
            return None
        stem_rx = lambda phrase: r"[\s-]+".join(
            re.escape(w[: max(3, min(len(w) - 2, 7))]) + "[а-яёa-z]*" for w in re.split(r"[\s-]+", phrase.lower()) if w
        )
        found = None
        for g in self.ix.glossary:  # роли с сокращением: РП, ГИП, АМ, SS…
            if not rules.RE_ROLE_HEAD.search(g["full"]):
                continue
            full = stem_rx(g["full"].replace("ё", "е"))
            if re.search(rf"(?<![А-ЯЁA-Zа-яёa-z]){re.escape(g['abbr'])}(?![А-ЯЁA-Zа-яёa-z])", text) or re.search(
                full, low
            ):
                # сокращение склоняется: «задачи Архитектора/ГИПа», «согласует с ГИПом»
                end = r"(?:а|у|ом|е|ы|ов|ам|ами|ах)?"
                rx = rf"(?<![А-ЯЁA-Zа-яёa-z]){re.escape(g['abbr'])}{end}(?![А-ЯЁA-Zа-яёa-z])|(?i:{full})"
                found = (f"{g['full'][0].upper()}{g['full'][1:]} ({g['abbr']})", rx, full)
                break
        if not found:  # роль без сокращения: «архитектор проекта», «логист»
            m = re.search(
                r"(?<![а-яё])((?:главн\w+\s+)?[а-яё-]*(?:архитектор|логист|аналитик|сметчик|координатор)\w*)(\s+проекта)?",
                low,
            )
            if not m:
                return None
            full = stem_rx(m.group(0).strip())
            found = (m.group(0).strip().capitalize(), f"(?i:{full})", full)
        rest = re.sub(found[2], " ", rules.RE_OVERVIEW.sub(" ", self._content(low)))
        extra = [t for t in tokens(rest) if not any(t.startswith(n) or n.startswith(t) for n in rules.OVERVIEW_NOISE)]
        return found[:2] if len(extra) <= 1 else None

    def _role_overview(self, t, role):
        """Обзор роли: предложения регламента, где роль отвечает за шаг или выполняет его, — каждое со своим пунктом.

        Заказчик: если ответ лежит в нескольких пунктах, показать все применимые и дать ссылку на каждый.
        """
        st, question, tr, allowed = t.st, t.question, t.tr, t.allowed
        name, rx = role[0], re.compile(role[1])
        found, forms = {}, set()  # подразделение -> [(вес, номер пункта в индексе, предложение)]; формы названия роли
        for i, c in enumerate(self.ix.clauses):
            if allowed is not None and c["doc"] not in allowed:
                continue
            best = None
            for sent in self.ix.sent_text[i]:
                m = rx.search(sent)
                if not m:
                    continue
                low = rules.norm(sent)
                # «Основные задачи Архитектора/ГИПа на этапе…:» — перечень обязанностей роли (так он записан в ТД)
                # роль — хозяйка задач, а не слово внутри элемента («…ведомости объемов работ ГИПа»)
                duty = re.search(r"отвечает|ответственность несет|ответственным является", low) or re.match(
                    r"(?:основные\s+)?задачи\s+(?:[а-яё]+\s*/\s*)?$", low[: m.start()]
                )
                acts = m.start() < 25 and re.match(r"\s+[а-яё]+(?:ет|ит|ют|ят|ется|ится)(?![а-яё])", low[m.end() :])
                weight = 2 if duty else 1 if acts else 0
                if weight:
                    forms.add(m.group(0))
                if weight and (best is None or weight > best[0]):
                    if sent.rstrip().endswith(":"):  # «Основные задачи ГИПа…:» — сами задачи в перечне под ней
                        parts = split_parts(c["text"])
                        j = next((k for k, p in enumerate(parts) if p.strip() == sent.strip()), None)
                        sent = " ".join(
                            [sent.strip()] + [parts[x] for x in list_after(parts, j)] if j is not None else [sent]
                        )
                    best = (weight, i, sent.strip())
            if best:
                found.setdefault(c["unit"], []).append(best)
        if not found:
            return None
        if "(" not in name:  # роль без сокращения называем так, как она названа в регламенте, а не в вопросе
            name = min(forms, key=len)
            name = name[:1].upper() + name[1:]
        unit = st.get("unit")
        if not unit and len(found) > 1:
            tr.append(f"Вопрос о роли «{name}» в целом; она описана в регламентах {len(found)} подразделений → уточняю")
            return self._clarify(
                st, t.user, question, list(found), 1, tr, "Работа этой роли в подразделениях устроена по-разному."
            )
        unit = unit or next(iter(found))
        if unit not in found:
            return None
        rows = sorted(sorted(found[unit], key=lambda r: (-r[0], r[1]))[:8], key=lambda r: r[1])
        clauses = [self.ix.clauses[i] for _, i, _ in rows]
        many_docs = len({c["doc"] for c in clauses}) > 1
        lines = [
            f"• {c['ref']}{' («' + c['doc_title'] + '»)' if many_docs else ''}, "
            f"{c['section_title'][:1].lower() + c['section_title'][1:]}: «{self._cut(sent, 240)}»"
            for c, (_, _, sent) in zip(clauses, rows, strict=True)
        ]
        cits = []
        for c, (_, _, sent) in zip(clauses, rows, strict=True):
            cit = self._cit(c)
            cit["highlight"] = [sent]
            cits.append(cit)
        tr.append(
            f"Вопрос о роли «{name}» в целом → собираю, за что она отвечает: найдено пунктов {len(found[unit])}, "
            f"показываю {len(rows)}, у каждого свой источник"
        )
        st["pending"] = {
            "type": "answer",
            "question": question,
            "units": [],
            "extra": [rules.QA, rules.FLAG],
            "cites": [c["id"] for c in clauses],
        }
        more = (
            f" Всего таких пунктов {len(found[unit])} — спросите про конкретный шаг, отвечу по пункту."
            if len(found[unit]) > len(rows)
            else ""
        )
        head = clauses[0]["doc_title"] if not many_docs else "регламентах подразделения"
        return {
            "decision": "answer",
            "mode": "overview",
            "question": question,
            "citations": cits,
            "coverage": 1.0,
            "options": [rules.QA_OPTION, rules.FLAG_OPTION],
            "text": f"Подразделение: {self.name(unit)}.\n\n{name} — что закреплено за ролью в "
            f"{'«' + head + '»' if not many_docs else head}:\n"
            + "\n".join(lines)
            + f"\n\nЭто выдержки из регламента.{more}",
        }

    # --- обзор процесса
    def _outline(self, t):
        """«Какие этапы проекта в ДБРЦТ?» — оглавление регламента: разделы по порядку, у каждого ссылка на первый пункт.

        Вопрос о процессе целиком не сводится к одному пункту; честный короткий ответ на него — структура документа,
        а подробности сотрудник получает следующим вопросом о конкретном этапе.
        """
        st, question, tr, allowed = t.st, t.question, t.tr, t.allowed
        low = rules.norm(question)
        docs = [d for d in self.docs if allowed is None or d["id"] in allowed]
        if st.get("unit"):  # подразделение известно — смотрим только его регламенты
            docs = [d for d in docs if d["unit"] == st["unit"]]
        want = {p for p in ("пресейл", "проект") if p[:6] in low}  # о каком процессе вопрос
        if want:
            fit = [d for d in docs if any(p in d.get("process", "") for p in want)]
            docs = fit or docs
        by_unit = {}
        for d in docs:
            by_unit.setdefault(d["unit"], []).append(d)
        if want:
            # Процесс описан у всех подразделений, где он есть в регламенте: пресейл у ИБ — отдельный документ, у ДБРЦТ
            # и ТД — разделы общего регламента. Уточняем подразделение по всем; внутри подразделения — документ ровно
            # об этом процессе, если он есть.
            for u, ds in by_unit.items():
                only = [d for d in ds if set(re.findall(r"пресейл|проект", d.get("process", ""))) == want]
                both = [d for d in ds if all(p in d.get("process", "") for p in want)]
                by_unit[u] = only or both or ds
        unit = st.get("unit")
        if not unit and len(by_unit) > 1:
            tr.append(f"Вопрос о процессе в целом; он описан в регламентах {len(by_unit)} подразделений → уточняю")
            return self._clarify(
                st, t.user, question, list(by_unit), 1, tr, "Этапы у подразделений называются и идут по-разному."
            )
        unit = unit or next(iter(by_unit), None)
        if unit not in by_unit:
            return None
        blocks, cits = [], []
        for d in by_unit[unit][:2]:
            seen, lines = set(), []
            for c in self.ix.clauses:
                if c["doc"] != d["id"] or c["section"] in seen or not c["section_title"]:
                    continue
                seen.add(c["section"])
                lines.append(f"{c['section']}. {c['section_title']}")
                if len(cits) < 12:
                    cits.append(self._cit(c))
            if lines:
                blocks.append(f"«{d['title']}» — разделов: {len(lines)}\n" + "\n".join(lines))
        if not blocks:
            return None
        tr.append(
            "Вопрос о процессе целиком → показываю разделы регламента по порядку, подробности — по вопросу об этапе"
        )
        st["pending"] = {
            "type": "answer",
            "question": question,
            "units": [],
            "extra": [rules.QA, rules.FLAG],
            "cites": [c["id"] for c in cits],
        }
        return {
            "decision": "answer",
            "mode": "outline",
            "question": question,
            "citations": cits,
            "coverage": 1.0,
            "options": [rules.QA_OPTION, rules.FLAG_OPTION],
            "text": f"Подразделение: {self.name(unit)}.\n\nЭтапы по регламенту:\n\n"
            + "\n\n".join(blocks)
            + "\n\nСпросите про конкретный этап — отвечу по пункту.",
        }
