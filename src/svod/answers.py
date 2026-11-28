"""Как собирается ответ по найденному пункту: короткая фраза, выдержка, пересказ модели, практика, оговорки.

Контракт. Сюда попадают только пункты, которые политика (agent.py) уже признала ответом. Этот модуль решает,
как показать ответ, и никогда — отвечать ли. Порядок сборки:
  1. «Коротко» — одно предложение пункта, которое отвечает на вопрос (без модели) или фраза модели, прошедшая проверку;
  2. текст: проверенный пересказ простым языком со ссылкой у каждого утверждения либо дословная выдержка;
  3. разъяснение службы качества при этом пункте — «практика применения» (аналогия заказчика: закон и судебная практика);
  4. оговорка, если пункт покрывает вопрос не полностью, и название документа вне базы, если пункт на него ссылается.
Всё, что показано без модели, — слова самого регламента и глоссария: добавить факт здесь нечем.
"""

from __future__ import annotations

import hashlib
import json
import re
import time

from . import ROOT, llm, loop, rules, verify
from .search import RE_ITEM, RE_XREF, split_parts, tokens

# «не менее чем за 3…» — срок вместе со своими словами-границами
# предложение перечня в индексе: вводная фраза с двоеточием и элемент («…следующие условия: • все задачи…»)
# вводная перечня альтернатив или условий: один элемент такого перечня — не ответ («одного из условий: подписан…»)
RE_ALTERNATIVES = re.compile(r"одн\w* из|любо\w* из|услови|следующ")
RE_INTRO_ITEM = re.compile(r"^(?P<intro>.+:)\s+(?P<item>(?:[•\-–]|\d{1,2}[.)]|[a-zа-я][.)])\s.+)$", re.S)
RE_QPHRASE = re.compile(
    r"(?:(?:не\s+(?:менее|позднее|ранее|реже|более|чаще)(?:\s+чем)?(?:\s+за|\s+через)?|в\s+течение|за|через|более|до"
    r"|максимум|минимум)\s+)?\d+(?:\s*[–-]\s*\d+)?\s*(?:\(?[а-яё]+\)?\s+)?(?:рабоч\w*\s+|календарн\w*\s+)?"
    r"(?:дн[яейюм]\w*|день|час\w*|недел\w*|месяц\w*|лет|год\w*|минут\w*|%|процент\w*|раз\w*\s+в\s+\w+)"
    r"(?:\s+(?:до|после|с\s+момента|с\s+даты|со\s+дня|от)\s+[^.;:,()]{3,70})?",
    re.I,
)


def _close(a, b, limit=2):
    """Строки отличаются не больше чем на limit правок (расстояние Левенштейна): опечатка модели в идентификаторе."""
    if abs(len(a) - len(b)) > limit:
        return False
    row = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        prev, row[0] = row[0], i
        for j, cb in enumerate(b, 1):
            prev, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, prev + (ca != cb))
    return row[-1] <= limit


# Заказчик (встреча 27.11): ответ службы качества не может противоречить регламенту, он только дополняет его.
PRIORITY = "Разъяснение службы качества дополняет пункт регламента и не отменяет его."


def cut_lines(text, n):
    """(выдержка не длиннее n знаков, сколько строк перечня не вошло). Перечень режется по границе элемента:
    обрыв на полуслове («• перевод проекта в Архив направлен на…») выглядит как правило, которого нет."""
    if len(text) <= n:
        return text, 0
    lines = text.split("\n")
    if len(lines) < 3:
        return text[:n].rsplit(" ", 1)[0] + "…", 0
    out, size = [], 0
    for k, line in enumerate(lines):
        if out and size + len(line) > n:
            return "\n".join(out), sum(1 for x in lines[k:] if x != "…")
        out.append(line)
        size += len(line) + 1
    return "\n".join(out), 0


def rows(k):
    return (
        "строка"
        if k % 10 == 1 and k % 100 != 11
        else "строки"
        if 2 <= k % 10 <= 4 and not 12 <= k % 100 <= 14
        else "строк"
    )


def lines_of(parts):
    """Предложения пункта → текст для показа: элементы списка и шаги — с новой строки, остальное подряд."""
    out = []
    for p in parts:
        p = p.strip()
        if out and not RE_ITEM.match(p) and not out[-1].endswith(":") and not RE_ITEM.match(out[-1]):
            out[-1] += " " + p
        else:
            out.append(p)
    return "\n".join(out)


class Answers:
    """Часть агента: сборка ответа. Использует self.ix, self.db, self.cfg, self.name, self._cit, self._cut."""

    # --- короткая фраза без модели
    def _short(self, question, clause, q4, content, soft):
        """«Коротко»: предложение пункта, отвечающее на вопрос, и исключение при нём. Только слова регламента.

        Строки нет, если отвечающее предложение не выделяется (низкое покрытие) или слишком длинно, чтобы быть
        короткой фразой: лучше без неё, чем обрезать правило.
        """
        # «Кто …?»: короткая фраза называет исполнителя именно того действия, о котором спросили. Сначала
        # предложение, где действие названо прямо, затем предложение с другим глаголом («приёмку выполняет ГИП»);
        # предложение, где действие лишь момент или причастие («после согласования сметы РП…»), не берётся.
        root = rules.action_root(self.ix.canon(question)) if q4 and q4[0] == "кто" else None
        need = self.cfg.get("short_coverage", 0.5)
        if q4 and q4[0] == "длительность":
            # «Сколько длится ретроспектива?» — отвечает единственное предложение пункта с длительностью
            timed = [p for p in split_parts(clause["text"]) if q4[2].search(rules.norm(p))]
            if len(timed) == 1 and len(timed[0]) <= self.cfg.get("short_max", 240):
                s = re.sub(r"^[•\-–]\s+", "", timed[0]).strip(" ;")
                return s[:1].lower() + s[1:] if s[1:2].islower() else s
        sent, cov = "", 0.0
        for accept in [lambda s: rules.acts(s, root), lambda s: not rules.mentions(s, root)] if root else [None]:
            sent, cov = self.ix.best_sentence(clause["id"], content, q4 and q4[2], soft, accept=accept)
            if sent and cov >= need:
                break
        if not sent or cov < need:
            return None
        if re.search(r"(?<![а-яё])(?:пп?|см)\.$", sent):  # поисковая единица оборвана на ссылке «в п.» — целиком
            sent = next((p for p in split_parts(clause["text"]) if p.startswith(sent)), sent)
        m = RE_INTRO_ITEM.match(sent)
        if m:
            # Элемент перечня читается вместе с вводной фразой. Если на вопрос отвечает сам элемент («Реестр рисков –
            # не реже одного…»), «Коротко» — это элемент. Если вводная фраза покрывает вопрос не хуже
            # («…следующие исходные данные: расчёт проекта»), отвечает весь перечень: его покажет выдержка.
            qt, _, alt = self.ix.expand(content)
            part = lambda s: self.ix._cover(qt, alt, set(tokens(s)), soft)
            if part(m.group("intro")) >= part(m.group("item")) or RE_ALTERNATIVES.search(m.group("intro").lower()):
                return None
            sent = m.group("item")
            # Элемент без вводной фразы должен сам нести ответ нужного типа. «Создаёт Заказ покупателя» без «не позднее
            # 3 рабочих дней…» не отвечает на «в какой срок»; «Закрывает карточку Проекта в CRM» без «Руководитель
            # проекта:» — на «кто»; строка перечня нецелевых расходов без «запрещено» читается как разрешение.
            if q4 and not self._item_answers(sent, clause, question, q4):
                return None
        sent = re.sub(r"\s+", " ", re.sub(r"(^|:\s*)[•\-–]\s+", r"\1", sent)).strip(" ;")
        if sent.endswith(":"):  # вводная фраза перечня — не ответ: перечень покажет выдержка
            return None
        if root and rules.RE_WHO_DOER.search(rules.norm(question)) and not self._has_doer(sent, question):
            return None  # «Закрывает карточку Проекта в CRM» без «Руководитель проекта:» на «кто» не отвечает
        if len(sent) > self.cfg.get("short_max", 240):
            # длинное предложение: на вопрос о сроке или числе отвечает сам срок, если он в предложении один
            found = [m.group(0).strip() for m in RE_QPHRASE.finditer(sent)]
            if not (q4 and q4[0] in ("срок", "длительность", "сколько", "как часто") and len(found) == 1):
                return None
            sent = found[0]
        parts = split_parts(clause["text"])
        k = next(
            (i for i, p in enumerate(parts) if verify.norm(p)[:60] and verify.norm(p)[:60] in verify.norm(sent)), None
        )
        nxt = parts[k + 1] if k is not None and k + 1 < len(parts) else ""
        if nxt and verify.RE_EXC_HEAD.match(
            nxt
        ):  # исключение идёт сразу за правилом: без него фраза вводит в заблуждение
            if len(sent) + len(nxt) <= 320:
                sent = sent.rstrip(".") + ". " + nxt
            else:
                sent = sent.rstrip(".") + ". Есть исключение — оно в выдержке ниже."
        # после «Коротко:» — со строчной, если это обычное слово, а не сокращение («РП», «SS»)
        return sent[:1].lower() + sent[1:] if sent[1:2].islower() else sent

    def _item_answers(self, item, clause, question, q4):
        """Элемент перечня сам отвечает на вопрос: в нём срок или частота, исполнитель («кто») или запрет («можно ли»)."""
        low = rules.norm(item)
        if q4[0] == "кто":  # «кому», «кем» — исполнитель назван в самом вопросе, ответ — адресат
            return self._has_doer(item, question) or not rules.RE_WHO_DOER.search(rules.norm(question))
        if q4[0] == "можно ли":  # запрет или разрешение пункта стоит не в элементе — элемент его не передаёт
            return bool(rules.RE_STRONG.search(low)) or not rules.RE_STRONG.search(rules.norm(clause["text"]))
        return bool(q4[2].search(low))

    def _abbr_line(self, text, question=""):
        """«Сокращения: РП — руководитель проекта; …» по глоссарию. Сокращение с двумя расшифровками не раскрываем."""
        used, seen, out = verify.abbrs(text), {}, []
        for g in self.ix.glossary:
            if g["abbr"] in used and g.get("exact", True):
                # первая расшифровка — из глоссария заказчика, в именительном падеже («АП — администратор проекта»);
                # формы в косвенном падеже из текста регламентов («администратора проекта») расшифровкой не считаем
                seen.setdefault(g["abbr"], {}).setdefault(frozenset(tokens(g["full"])), g["full"])
        for abbr, forms in seen.items():
            if len(forms) == 1 and abbr not in verify.abbrs(question):
                full = next(iter(forms.values()))
                out.append(f"{abbr} — {full[:1].lower() + full[1:] if not full[:2].isupper() else full}")
        return ("Сокращения: " + "; ".join(sorted(out)[:6]) + ".") if out else ""

    def _extract(self, t, top, hits):
        """Ответ без модели: короткая фраза и дословная выдержка. Вернуть {text, short}."""
        question, c = t.question, top[0]
        short = self._short(question, c, t.q4, t.content, t.soft) if t.content else None
        excerpt = lines_of(self.ix.sentences(question, c, gaps=True))
        head = f"[1] {c['doc_title']}, {c['ref']}"
        if short:
            # выдержку повторяем, только если в ней есть что-то сверх короткой фразы: условия, шаги, перечень
            more = (
                verify.norm(excerpt) not in verify.norm(short)
                and len(verify.norm(excerpt)) > len(verify.norm(short)) + 15
            )
            body = f"Коротко: {short}\n\n" + (f"{head}:\n{self._quote(excerpt, c)}" if more else f"Источник: {head}.")
            also = [f"[{i}] {x['doc_title']}, {x['ref']} — {x['section_title']}" for i, x in enumerate(top[1:], 2)]
            if also:
                body += "\nСм. также: " + "; ".join(also) + "."
        else:
            body = "\n\n".join(
                f"[{i}] {x['doc_title']}, {x['ref']}:\n{self._quote(lines_of(self.ix.sentences(question, x, gaps=True)), x)}"
                for i, x in enumerate(top[:2], 1)
            )
        return {"text": body, "short": short}

    def _quote(self, excerpt, clause):
        """Выдержка в кавычках: проза до 700 знаков, перечень до 1200 и только целыми элементами."""
        text, rest = cut_lines(excerpt, 1200 if excerpt.count("\n") >= 2 else 700)
        return f"«{text}»" + (f"\n(… ещё {rest} {rows(rest)} перечня — в {clause['ref']})" if rest else "")

    # --- пересказ моделью с проверкой
    def _retell(self, question, unit, top, cov, tr):
        """Пересказ простым языком. Вернуть {mode, text?, lead?, checks, refused?, top} или None.

        None — модель считает, что пункты не отвечают, а совпадение слов невысокое: ответа нет (вызывающий код
        передаёт вопрос в службу качества). Во всех остальных случаях сотрудник получает ответ: проверенный пересказ,
        пересказ с заменой непрошедших утверждений дословным предложением или выдержку целиком.
        """
        cfg, ids, terms = self.cfg, [c["id"] for c in top], self._terms(question, top)
        key = self._retell_key(question, unit, top)
        out = self._cached_retell(key)
        cached = out is not None
        if cached:
            tr.append(
                "Тот же вопрос по тем же пунктам уже пересказывался, и пересказ прошёл проверку → беру его из кэша, "
                "модель не вызываю; проверка повторяется"
            )
        else:
            out = llm.answer(question, top, terms, self.name(unit))
        if out is None:
            tr.append(
                {
                    "queue": "Все слоты модели заняты, и очередь полна → не жду, отвечаю словами пункта",
                    "breaker": "Модель недоступна: несколько сбоев подряд, пауза → не жду, отвечаю словами пункта",
                }.get(llm.was_busy(), "Модель не ответила по схеме → дословная выдержка из пункта")
            )
            return {"mode": "extract", "checks": None, "top": top}
        if not out.get("answerable") or not out["claims"]:
            if cov < cfg["sure_coverage"]:
                tr.append("Модель: найденные пункты не отвечают на вопрос → не отвечаю")
                return None
            tr.append(f"Модель не подтвердила ответ, но совпадение {cov:.0%} → дословная выдержка с оговоркой")
            return {"mode": "extract", "checks": None, "refused": True, "top": top}

        def judge(o):
            for cl in o["claims"]:
                cl["cite"] = self._norm_cites(cl.get("cite", []), ids)
            per = verify.review(o["claims"], self.ix.by_id, unit, question, set(ids), self.terms, self.codes)
            for c in top:  # исключение, стоящее в пункте сразу за процитированным правилом, не должно потеряться
                mine = [k for k, cl in enumerate(o["claims"]) if c["id"] in cl["cite"]]
                miss = verify.lost_exception([o["claims"][k] for k in mine], c) if mine else ""
                if miss and not per[mine[0]]:
                    per[mine[0]].append(f"потеряно исключение из пункта: «{miss[:90]}»")
            return per

        flat = lambda per: [f"{i}: {p}" for i, ps in enumerate(per, 1) for p in ps]
        per, retried = judge(out), False
        first = flat(per)
        if first and cached:  # проверка стала строже, чем при записи в кэш: запись больше не годится
            self.db.q("delete from retells where key=?", key)
            tr.append("Пересказ из кэша не прошёл нынешнюю проверку → запись удалена, спрашиваю модель заново")
            return self._retell(question, unit, top, cov, tr)
        if first and cfg.get("llm_retries", 1) > 0:
            tr.append(f"Проверка нашла нарушения ({'; '.join(first)}) → возвращаю их модели, вторая попытка")
            prev = {"claims": out["claims"], "lead": out.get("lead", ""), "answerable": True}
            again = llm.answer(question, top, terms, self.name(unit), feedback=first, previous=prev)
            if again and again.get("answerable") and again["claims"]:
                per2 = judge(again)
                if len(flat(per2)) < len(first):
                    out, per, retried = again, per2, True
        if llm.judge_enabled(cfg) and not (cached and out.get("_judged")):
            # Вторая модель-судья проверяет смысл утверждений, уже прошедших проверку кодом. Она может только снять
            # утверждение (его место займёт дословное предложение пункта), но не вернуть отклонённое и не решить,
            # отвечать ли на вопрос.
            fine = [k for k, ps in enumerate(per) if not ps]
            bad = llm.judge([out["claims"][k] for k in fine])
            if bad is None:
                tr.append("Модель-судья не ответила по схеме → остаётся решение проверки кодом")
            else:
                for j, why in bad.items():
                    per[fine[j - 1]].append(f"модель-судья: {why}")
                if bad and cached:
                    self.db.q("delete from retells where key=?", key)
                tr.append(
                    f"Модель-судья проверила смысл {len(fine)} утв.: "
                    + (f"не подтвердила {len(bad)} → заменяю их дословным предложением пункта" if bad else "все верны")
                )
                out["_judged"] = not bad
        checks, claims = flat(per), out["claims"]
        good = [cl for cl, ps in zip(claims, per, strict=True) if not ps]
        if not good:
            tr.append(f"Проверка не пройдена ({'; '.join(checks)}) → пересказ отброшен, дословная выдержка")
            return {"mode": "extract", "checks": checks, "top": top}
        used = [x for cl in good for x in cl["cite"]]
        top = sorted(top, key=lambda c: used.index(c["id"]) if c["id"] in used else len(used))  # опора ответа — первой
        idx, lines, swapped = {c["id"]: i for i, c in enumerate(top, 1)}, [], 0
        for cl, ps in zip(claims, per, strict=True):
            if not ps:
                lines.append(f"• {cl['text']} [{', '.join(str(idx.get(x, '?')) for x in cl['cite'])}]")
                continue
            src = next((self.ix.by_id[x] for x in cl["cite"] if x in ids), None)
            if (
                src is not None
            ):  # непрошедшее утверждение — дословным предложением того же пункта, а не сбросом всего ответа
                swapped += 1
                lines.append(
                    f"• «{self._cut(lines_of(self.ix.sentences(question, src, limit=1)), 400)}» [{idx[src['id']]}]"
                )
        n = len(claims)
        lead = out.get("lead") or ""
        lead = (
            lead.rstrip(". ") + "."
            if verify.lead_ok(lead, good, self.ix.by_id, question, self.terms, self.codes)
            else ""
        )
        tr.append(
            f"Модель пересказала {n} утв.; проверку прошли {len(good)} из {n}"
            + (" (со второй попытки)" if retried else "")
            + (f"; {swapped} заменено дословным предложением пункта" if swapped else "")
            + ": цитата, числа, сокращения, запрет, условия, подразделение"
        )
        if key and not cached and not checks:  # в кэш — только пересказ, прошедший проверку целиком
            self.db.q(
                "insert or replace into retells(key, ts, question, unit, ids, model, output, hits) values(?,?,?,?,?,?,?,0)",
                key,
                time.time(),
                self._retell_norm(question),
                unit,
                json.dumps(ids),
                llm.configured_model(),
                json.dumps(out, ensure_ascii=False),
            )
        if len(lines) == 1 and not swapped:
            # Одно утверждение: короткая фраза и пересказ повторяли бы друг друга — оставляем проверенное утверждение
            # строкой «Коротко» и ссылку на пункт, как в ответе без модели.
            lead, c0 = good[0]["text"].strip(), top[0]
            lines = [f"Источник: [1] {c0['doc_title']}, {c0['ref']}."]
        return {"mode": "model", "text": "\n".join(lines), "lead": lead, "checks": checks, "top": top}

    # --- кэш проверенных пересказов
    def _retell_norm(self, question):
        """Вопрос для кэша: словами регламентов (жаргон и опечатки исправлены), без знаков и регистра."""
        return re.sub(r"\W+", " ", rules.norm(self.ix.canon(question))).strip()

    def _retell_key(self, question, unit, top):
        """Ключ кэша: вопрос, подразделение, пункты вместе с их хешами, модель и версия инструкции модели.

        Изменился пункт, модель или инструкция — ключ другой, и модель пересказывает заново. Проверка (verify.py)
        в ключ не входит: она повторяется при каждом попадании в кэш.
        """
        if not self.cfg.get("retell_cache", True) or not llm.enabled():
            return None
        parts = [self._retell_norm(question), unit or "", llm.configured_model(), llm.PROMPT_SHA]
        parts += [f"{c['id']}@{c.get('sha', '')}" for c in top]
        return hashlib.sha256("\n".join(parts).encode()).hexdigest()

    def _cached_retell(self, key):
        """Ответ модели из кэша или None. Запись старше retell_cache_days дней не используется."""
        if not key:
            return None
        days = self.cfg.get("retell_cache_days", 30)
        row = self.db.one("select output, ts from retells where key=?", key)
        if not row or time.time() - row["ts"] > days * 86400:
            return None
        self.db.q("update retells set hits=hits+1 where key=?", key)
        llm.count("cache_hits")
        return json.loads(row["output"])

    def forget_retell(self, event):
        """Служба качества отметила ответ неверным: пересказы на этот вопрос из кэша больше не используются."""
        row = self.db.one("select question from events where id=?", event)
        if row and row["question"]:
            self.db.q("delete from retells where question=?", self._retell_norm(row["question"]))

    @staticmethod
    def _norm_cites(raw, ids):
        """Ссылки модели → id выданных пунктов: «[IB-PROJECT#33.1]», «п. 33.1», «IB-PROJECT 33.1», «a, b», кириллица."""
        look = str.maketrans("АВЕКМНОРСТХаеорсх", "ABEKMHOPCTXaeopcx")
        out = []
        for x in raw if isinstance(raw, list) else [raw]:
            for part in re.split(r"[,;]\s*|\s+и\s+", str(x)):
                p = re.sub(r"^п\.\s*", "", part.strip().strip("[]()«»\"' ")).translate(look)
                p = re.sub(r"\s*#\s*|\s+(?=\d)", "#", p)
                if not p:
                    continue
                hit = [i for i in ids if i.upper() == p.upper()]
                if not hit and "#" not in p:  # голый номер «33.1» — только если он однозначен среди выданных пунктов
                    hit = [i for i in ids if i.endswith("#" + p)]
                if not hit and "#" in p:  # опечатка в имени документа при верном номере пункта: «IB-RESALE#15.7»
                    doc, no = p.upper().split("#", 1)
                    hit = [i for i in ids if i.upper().endswith("#" + no) and _close(i.upper().split("#")[0], doc)]
                if not hit and len(ids) == 1:  # выдан один пункт: ссылка относится к нему, цитату всё равно проверим
                    hit = ids
                out.append(hit[0] if len(hit) == 1 else p)
        return out

    def _terms(self, question, top):
        """Расшифровки сокращений из самих регламентов — модель не должна гадать, что такое «ПА»."""
        seen, out = set(), []
        used = verify.abbrs(question + " " + " ".join(c["text"] for c in top))
        for g in self.ix.glossary:
            key = (g["abbr"], frozenset(tokens(g["full"])))
            if g["abbr"] in used and key not in seen:
                seen.add(key)
                out.append(g)
        return out[:10]

    # --- ответ по пункту
    def _parent_first(self, hits, t):
        """Пункт-родитель раньше своего подпункта, если отвечает сам родитель.

        Подпункт ищется вместе со строкой родителя («33.1. За закрытие… отвечает РП» для 33.1.1), поэтому по словам
        он не хуже. Но ответ стоит в родителе — его и показываем первым.
        """
        if len(hits) < 2 or not t.content:
            return hits
        first, no = hits[0], hits[0].clause["no"]
        parent_no = no.rsplit("/", 1)[0] if "/" in no else ".".join(no.split(".")[:-1])
        k = next(
            (i for i, h in enumerate(hits) if h.clause["no"] == parent_no and h.clause["doc"] == first.clause["doc"]),
            None,
        )
        if not k:
            return hits
        must = t.q4 and t.q4[2]
        own = lambda h: self.ix.best_sentence(h.clause["id"], t.content, must, t.soft, own=True)[1]
        if own(hits[k]) > own(first):
            t.tr.append(f"Ответ стоит в самом {hits[k].clause['ref']}, а не в его подпункте → показываю его первым")
            return [hits[k]] + hits[:k] + hits[k + 1 :]
        return hits

    def _answer(self, t, unit, hits, note=""):
        """Ответ по пунктам одного подразделения. None — ответа нет (модель не подтвердила при невысоком совпадении)."""
        cfg, st, question, tr = self.cfg, t.st, t.question, t.tr
        hits = self._parent_first(hits, t)
        top = [h.clause for h in hits][: cfg["top_k"]]
        cov = max(h.cov for h in hits)
        for k in cfg.get("conflicts", []):  # известные противоречия: однозначно не отвечаем
            topic = not k.get("when") or re.search(k["when"], rules.norm(question))
            if topic and any(c["id"] in k["clauses"] for c in top[:2]):  # только если вопрос о предмете противоречия
                cl = [self.ix.by_id[i] for i in k["clauses"] if i in self.ix.by_id]
                refs = " и ".join(c["no"] for c in cl)
                tr.append(f"Пункты {refs} противоречат друг другу ({k['note']}) → однозначный ответ не даю")
                lead = (
                    f"Однозначный ответ дать не могу: в регламенте «{cl[0]['doc_title']}» пункты {refs} расходятся "
                    f"({k['note']}).\n\n"
                    + "\n\n".join(f"[{i}] {c['ref']}:\n«{self._cut(c['text'], 500)}»" for i, c in enumerate(cl, 1))
                )
                return self._escalate(t, f"противоречие пунктов: {k['note']}", [c["id"] for c in cl], lead=lead)
        clash = self._clash(t, top)
        if clash:
            return clash
        br = self._branches(top[0], question)
        if br and t.q4 and t.q4[0] != "можно ли" and t.q4[3] and not any(t.q4[2].search(rules.norm(b[1])) for b in br):
            # вопрос о сроке, числе, частоте: ответ («в течение 6 месяцев … SS обязан связаться») стоит до развилки,
            # а не в её ветках («если изменений нет…») — случай не уточняем и ветку не выбираем
            tr.append(f"Случаи в {top[0]['ref']} не содержат ответа типа «{t.q4[0]}» → отвечаю пунктом целиком")
            br = []
        if br and t.q4 and t.q4[0] == "кто":
            # «Кто на пресейле назначает архитектора?»: исполнитель действия вопроса назван только в одном из случаев,
            # и это найденный пункт — отвечаем пунктом как обычно, не спрашивая о случае и не называя его «вашим»
            # («после чего РМ назначает Архитектора» есть только при «данных для оценки достаточно», п. 2.1.2)
            root = rules.action_root(self.ix.canon(question))
            whole = br[0][2]["id"] != br[1][2]["id"]  # случаи — соседние пункты: исполнитель может быть дальше в пункте
            acting = [
                k
                for k, b in enumerate(br)
                if root
                and any(
                    rules.acts(s, root) and self._has_doer(s, question)
                    for s in split_parts(b[2]["text"] if whole else b[1])
                )
            ]
            if len(acting) == 1 and br[acting[0]][2]["id"] == top[0]["id"]:
                tr.append(
                    f"Исполнитель действия «{root}…» назван только в случае «{br[acting[0]][0]}» → случай не уточняю"
                )
                br = []
        if br:
            names = " / ".join(f"«{b[0]}»" for b in br)
            k = self._choose(question, br)
            if k is None:
                tr.append(f"В {top[0]['ref']} два взаимоисключающих случая: {names} → уточняю случай, а не выбираю сам")
                return self._ask_case(st, question, unit, br, shown=t.part)
            tr.append(f"В пункте два случая: {names}; вопрос указывает на «{br[k][0]}»")
            return self._case_answer(st, question, unit, br, k)
        base = self._extract(t, top, hits)
        risky = [c["ref"] for c in top if c["id"] in self.ix.suspect]
        told = None
        if risky:
            tr.append(
                f"В {', '.join(risky)} есть текст, похожий на команду для модели → модели пункт не передаю, показываю дословно"
            )
        elif not llm.enabled():
            tr.append(
                "Отвечаю словами пункта: короткая фраза и выдержка"
                if base["short"]
                else "Отвечаю дословной выдержкой из пункта"
            )
        elif t.defer:
            tr.append(
                "Мгновенный ответ — словами пункта; пересказ простым языком готовится и заменит его после проверки"
            )
        else:
            told = self._retell(question, unit, top, cov, tr)
            if told is None:
                return None
        r = self._assemble(t, unit, top, cov, base, told, note)
        if llm.enabled() and not risky and t.defer:
            r["refine"] = True
            st["refine"] = {"question": question, "unit": unit, "ids": [c["id"] for c in top], "cov": cov, "note": note}
            st["refine"].update(q4=t.q4 and t.q4[0], content=t.content, soft=sorted(t.soft))
        return r

    def _clash(self, t, top):
        """Противоречие между двумя пунктами ответа из одного регламента — вторая модель (llm_conflicts, по умолчанию
        выключено). Модель только подаёт сигнал: обе её выдержки должны дословно стоять в своих пунктах, иначе сигнал
        не принимается. Принятый сигнал делает агента осторожнее — вместо ответа письмо в службу качества с обоими
        пунктами; превратить письмо или уточнение в ответ он не может. В двухфазном ответе проверка не идёт:
        сотрудник не ждёт второй вызов модели."""
        if t.defer or len(top) < 2 or top[0]["doc"] != top[1]["doc"] or not llm.conflicts_enabled(self.cfg):
            return None
        a, b = top[0], top[1]
        out = llm.conflict(t.question, a, b)
        if not out or not out["conflict"]:
            return None
        if not (verify.quote_in(out["quote1"], a["text"]) and verify.quote_in(out["quote2"], b["text"])):
            t.tr.append(
                f"Модель увидела расхождение {a['ref']} и {b['ref']}, но её выдержек нет в пунктах → не принимаю"
            )
            return None
        why = out["why"].strip().rstrip(".")[:200] or "пункты предписывают разное"
        t.tr.append(
            f"Модель нашла расхождение {a['ref']} и {b['ref']} ({why}); выдержки сверены → однозначно не отвечаю"
        )
        lead = (
            f"Однозначный ответ дать не могу: в регламенте «{a['doc_title']}» пункты {a['no']} и {b['no']} "
            f"расходятся ({why}).\n\n"
            + "\n\n".join(f"[{i}] {c['ref']}:\n«{self._cut(c['text'], 500)}»" for i, c in enumerate((a, b), 1))
        )
        return self._escalate(t, f"противоречие пунктов: {why}", [a["id"], b["id"]], lead=lead)

    def _assemble(self, t, unit, top, cov, base, told, note=""):
        """Итоговый текст ответа из готовых частей. Вызывается и для мгновенного ответа, и после пересказа модели."""
        cfg, st, question, tr = self.cfg, t.st, t.question, t.tr
        mode, checks, refused, short = "extract", None, False, base["short"]
        text = base["text"]
        if told:
            checks, refused, top = told.get("checks"), bool(told.get("refused")), told.get("top", top)
            if told["mode"] == "model":
                mode, short = "model", told.get("lead") or None
                text = (f"Коротко: {short}\n\n" if short else "") + told["text"]
        caveat, unk = "", self.ix.unknown(t.content or self._content(question))  # без слов типа вопроса («длятся»)
        if refused:
            caveat = (
                "\n\nОговорка: модель не подтвердила, что пункт полностью отвечает на вопрос. "
                "Проверьте по ссылке или спросите службу качества."
            )
        elif unk:
            caveat = f"\n\nОговорка: в регламентах не встречается «{', '.join(unk)}» — эту часть вопроса уточните в службе качества."
            tr.append(f"Слов «{', '.join(unk)}» в регламентах нет → ответ с оговоркой")
        elif cov < cfg["sure_coverage"]:
            caveat = (
                f"\n\nОговорка: пункт отвечает на вопрос не полностью (совпадение {int(cov * 100)}%). "
                "Проверьте по ссылке или спросите службу качества."
            )
            # проценты вниз: 74,6 % — «74 % ниже 75 %», а не «75 % ниже 75 %»
            tr.append(f"Совпадение {int(cov * 100)}% ниже {cfg['sure_coverage']:.0%} → ответ с оговоркой")
        case = self._your_case(question, top[0])
        if case:  # число из вопроса и условие пункта сравнивает код, а не модель
            text += f"\n\n{case}"
            tr.append(f"Число из вопроса сравнил с условием {top[0]['ref']} кодом → {case.split(': ', 1)[1][:160]}")
        abbr = self._abbr_line(re.sub(r"\nСм\. также:.*", "", text), question)
        tail = f"\n\n{abbr}" if abbr else ""
        ext = self._external(top[:2])
        if ext:  # заказчик: документ, которого нет в базе, нужно назвать
            tail += f"\n\nПодробнее — в документе «{ext}»: пункт ссылается на него, в базе агента этого документа нет."
            tr.append(f"Пункт ссылается на документ вне базы («{ext}») → называю его")
        prac = self._practice([c["id"] for c in top[:2]], unit, question)
        if prac:
            tr.append(
                f"К пункту привязано разъяснений службы качества: {len(prac)} → показываю практику рядом с нормой"
            )
            tail += "".join(
                f"\n\nПрактика применения — разъяснение службы качества от {p['date']} на вопрос «{p['question']}»:\n"
                f"«{p['answer']}»"
                for p in prac
            )
            warn = loop.conflict_note(
                [x for p in prac for x in verify.contradicts(p["answer"], [self.ix.by_id[i] for i in p["clauses"]])]
            )
            tail += f"\n{warn or PRIORITY}"
            if warn:
                tr.append("Разъяснение расходится с пунктом регламента → предупреждаю: действует регламент")
        also = self._consider(t, top, text)
        if also:  # содержимое связанных пунктов вместо голого списка ссылок «См. также»
            text = re.sub(r"\nСм\. также:[^\n]*", "", text)
            tail += "\n\nУчтите также:\n" + "\n".join(also)
            tr.append(f"Связанные правила из найденных пунктов: {len(also)} → «Учтите также», словами регламента")
        hints = self._outside(question)
        if hints:
            tail += (  # пометка — в заголовке блока: чат рисует абзацы над списком
                "\n\nВне регламентов, к сведению (это не правило компании, а указание на закон; если вопрос важен, "
                "уточните у юриста):\n" + "\n".join(f"• {h['text']} ({h['source']})" for h in hints)
            )
            tr.append("Справочник внешних норм: " + ", ".join(h["source"] for h in hints) + " → «вне регламентов»")
        st["pending"] = {
            "type": "answer",
            "question": question,
            "units": [],
            "extra": [rules.QA, rules.FLAG],
            "cites": [c["id"] for c in top],
        }
        # исправленную опечатку сотрудник видит в самом ответе: если слово понято неверно, это заметно сразу
        typos = self.ix.typos(question)
        fixed = (" Исправил опечатку: " + ", ".join(f"«{a}» → «{b}»" for a, b in typos) + ".") if typos else ""
        return {
            "decision": "answer",
            "text": f"Подразделение: {self.name(unit)}.{note}{fixed}\n\n{text}{caveat}{tail}",
            "citations": [self._cit(c, question) for c in top],
            "coverage": round(cov, 2),
            "checks": checks,
            "mode": mode,
            "short": short,
            "question": question,
            "options": [rules.QA_OPTION, rules.FLAG_OPTION],
            "practice": prac,
        }

    def _consider(self, t, top, shown):
        """«Учтите также»: что ещё важно для этой ситуации кроме прямого ответа.

        Заказчик (встреча 27.11): эксперт службы качества, кроме ответа на прямой вопрос, говорит «и ещё учти,
        пожалуйста, вот это»; ответ без этого ценен намного меньше. Берутся следующие найденные пункты того же
        подразделения: их предложение, ближе всего к вопросу, с условием, исключением, сроком, запретом или исполнителем,
        которого ещё нет в ответе. Только слова регламента и ссылка на пункт.
        """
        out, seen, linked = [], verify.norm(shown), set()
        # Пункт ответа сам отсылает к другому пункту («документы, перечисленные в п. 11.4»): тот пункт показывается
        # с начала, а не одним предложением, ближайшим к вопросу, — иначе перечень документов потерялся бы.
        for rc, why in self._linked(top[0]):
            linked.add(rc["id"])
            body = " ".join(split_parts(rc["text"]))
            if len(body) > 420:
                body = body[:420].rsplit(" ", 1)[0] + f"… (полностью — в {rc['ref']})"
            where = rc["ref"] if rc["doc"] == top[0]["doc"] else f"{rc['doc_title']}, {rc['ref']}"
            out.append(f"• {where} ({why}): «{body}»")
        for c in top[1:3]:
            if c["id"] in linked:
                continue
            sent, cov = self.ix.best_sentence(c["id"], t.content, None, t.soft)
            # Поисковая единица режется и после «п.»: «…в рамках п. 8.4 – наличия…» стала бы «8.4 – наличия…».
            # Показываем предложение целиком, как его режет split_parts.
            if sent:
                sent = next((p for p in split_parts(c["text"]) if sent.strip() in p), sent)
            sent = re.sub(r"\s+", " ", re.sub(r"(^|:\s*)[•\-–]\s+", r"\1", sent or "")).strip(" ;")
            if not sent or cov < 0.3 or verify.norm(sent)[:60] in seen:
                continue
            low = rules.norm(sent)
            if not (
                verify.RE_COND.search(low)
                or RE_QPHRASE.search(sent)
                or rules.RE_STRONG.search(low)
                or rules.RE_DOER.search(sent)
            ):
                continue
            where = c["ref"] if c["doc"] == top[0]["doc"] else f"{c['doc_title']}, {c['ref']}"
            out.append(f"• {where}: «{self._cut(sent, 320)}»")  # целое предложение: срок в конце не теряется
        return out

    def _your_case(self, question, clause):
        """Проверка числового условия пункта величиной из вопроса — кодом, без модели. Строка или None.

        «SS не отвечает 3 рабочих дня — карточку отклонят?» при пункте «…более 5 рабочих дней карточка переводится
        в статус «Отклонён»»: пункт остаётся ответом, а сотрудник видит, что при 3 рабочих днях условие не выполняется.
        Если условий в пункте несколько (развилка «более 1, но не более 3 рабочих дней» / «более 3 рабочих дней»),
        называется то, что выполняется. Сравниваются только одинаковые единицы: «6 дней» против «более 5 рабочих
        дней» не сравнивается — сотрудник получает подсказку пересчитать в рабочие дни. Фраза условная («при 3
        рабочих днях…»): она верна арифметически, что бы ни значило число в вопросе.
        """
        low = rules.norm(question)
        found = list(rules.RE_QUANTITY.finditer(low))
        qs = rules.quantities(question)
        if len(qs) != 1 or len(found) != 1:
            return None
        # «не отвечает более 5 рабочих дней» — в вопросе уже граница, а не величина: сравнивать нечего
        if re.search(
            r"(?<![а-яё])(более|менее|больше|меньше|свыше|до|от|не\s+(?:более|менее|больше|меньше|позднее|ранее|свыше))\s+(?:чем\s+)?$",
            low[: found[0].start()],
        ):
            return None
        v, unit, qual = qs[0]
        said = re.sub(r"\s+", " ", found[0].group(0)).strip()
        rows = []
        for s in split_parts(clause["text"]):
            conds = [c for c in rules.conditions(s) if c[2] == unit]
            if not conds:
                continue
            if any(c[3] != qual for c in conds):
                want = next((c[3] for c in conds if c[3]), None)
                if not want or qual:  # «3 календарных» против «рабочих» или наоборот — молчим, пункт виден целиком
                    return None
                days = "рабочие" if want == "рабоч" else "календарные"
                return (
                    f"Проверка условия: в пункте — «{conds[0][4]}», а в вопросе — «{said}»: сравнить нельзя, "
                    f"пересчитайте в {days} дни."
                )
            rows.append((s, " и ".join(c[4] for c in conds), all(rules.holds(v, c[0], c[1]) for c in conds)))
        if not rows:
            return None
        head = f"Проверка условия для «{said}» из вопроса:"
        if len(rows) == 1:
            s, cond, ok = rows[0]
            return f"{head} условие пункта «{cond}» {'выполняется' if ok else 'не выполняется'}."
        fit = [r for r in rows if r[2]]
        if len(fit) == 1:
            s, cond, _ = fit[0]
            return f"{head} подходит условие «{cond}» — «{self._cut(s, 300)}»"
        conds = "; ".join(f"«{r[1]}»" for r in rows)
        return f"{head} " + (
            f"выполняется несколько условий пункта: {conds}."
            if fit
            else f"не выполняется ни одно условие пункта: {conds}."
        )

    def _linked(self, c):
        """Пункты, связанные с пунктом ответа: [(пункт, почему)].

        Две связи: пункт сам ссылается на другой пункт или раздел своего регламента («документы, перечисленные
        в п. 11.4», «см. раздел 6»), и связь из реестра службы качества (settings: links — «п. 8.4 → п. 8.5–8.8»).
        Ссылка на несуществующий пункт пропускается: её показывает нормоконтроль.
        """
        out, seen = [], {c["id"]}
        for m in RE_XREF.finditer(c["text"]):
            no, doc = m.group(1), c["doc"]
            whole = m.group(0).lower().startswith("раздел")
            rc = self.ix.by_id.get(f"{doc}#{no}") or (self.ix.by_id.get(f"{doc}#{no}.1") if whole else None)
            if rc and rc["id"] not in seen:
                seen.add(rc["id"])
                out.append((rc, f"на него ссылается {c['ref']}"))
        for i in self.cfg.get("links", {}).get(c["id"], []):
            rc = self.ix.by_id.get(i)
            if rc and rc["id"] not in seen:
                seen.add(rc["id"])
                out.append((rc, f"связан с {c['ref']} по реестру службы качества"))
        return out[:3]

    def _outside(self, question):
        """Справочник внешних норм (config/external_hints.json): на какой закон обратить внимание в этой ситуации.

        Организаторы (чат задачи, 27.11): информацию из регламентов наружу отдавать нельзя, а дополнять ответ из
        регламента сведениями извне можно; полный ответ — ответ из регламента и совет учесть аспекты конкретного
        случая. Справочник ведёт служба качества или юрист; в модель и в интернет ничего не уходит.
        """
        if not self.cfg.get("external_hints", True):
            return []
        if not hasattr(self, "_hints"):
            p = ROOT / "config" / "external_hints.json"
            self._hints = json.loads(p.read_text("utf-8")).get("hints", []) if p.exists() else []
        low = rules.norm(self.ix.canon(question))
        return [h for h in self._hints if re.search(h["if"], low) and re.search(h.get("and") or ".", low)][:2]

    def _external(self, clauses):
        """Название документа вне базы, на который ссылается пункт («регламент подбора субподрядчиков»), или None."""
        known = " ".join(d["title"].lower() for d in self.docs)
        for c in clauses:
            for m in rules.RE_EXT.finditer(c["text"]):
                name = re.sub(r"\s+", " ", m.group(1)).strip()
                if not all(w in known for w in tokens(name)[1:3]):  # не название одного из загруженных регламентов
                    return name
        return None

    def _compare(self, st, question, ok, tr, missing=()):
        tops = [(u, r[0].clause) for u, r in ok.items()]
        cut = lambda c: cut_lines(lines_of(self.ix.sentences(question, c, gaps=True)), 500)
        more = lambda c, k: (
            f"\n(… ещё {k} {rows(k)} перечня — в {c['ref']})" if k else ""
        )  # перечень не выглядит полным
        table = [
            {
                "unit": self.name(u),
                "doc": c["doc_title"],
                "ref": c["ref"],
                "id": c["id"],
                "text": cut(c)[0] + more(c, cut(c)[1]),
            }
            for u, c in tops
        ]
        st["pending"] = {
            "type": "compare",
            "question": question,
            "units": [u for u, _ in tops],
            "extra": [rules.QA],
            "cites": [c["id"] for _, c in tops],
        }
        tr.append(
            f"Показываю правила {len(tops)} подразделений раздельно, в одно правило не объединяю"
            if len(tops) > 1
            else "Правило нашлось у одного из названных подразделений → показываю его и не переношу на остальные"
        )
        gap = ""
        if missing:  # комплексный проект: о подразделении без правила говорим прямо, а не молчим
            names = ", ".join(f"«{self.name(u)}»" for u in missing)
            st["pending"]["reason"] = f"комплексный проект: в регламентах подразделения {names} правила нет"
            gap = (
                f"\n\nВ регламентах подразделения {names} такого правила не нашёл — правило другого подразделения на него "
                "не переношу. Уточните в службе качества."
            )
            tr.append(f"Для {names} правила нет → сообщаю об этом, чужое правило не подставляю")
        text = (
            "Правила по подразделениям — в одно правило их не объединяю:\n\n"
            + "\n\n".join(f"{t['unit']} — {t['doc']}, {t['ref']}:\n«{t['text']}»" for t in table)
            + gap
            + ("\n\nВыберите вариант — отвечу по нему." if len(tops) > 1 else "")
        )
        return {
            "decision": "compare",
            "question": question,
            "text": text,
            "table": table,
            "citations": [self._cit(c, question) for _, c in tops],
            "options": ([self.name(u) for u, _ in tops] if len(tops) > 1 else [])
            + [rules.QA_OPTION if missing else "Ничего не подходит — спросить службу качества"],
        }

    # --- практика: разъяснения службы качества
    def _note_sim(self, question, n):
        """Смысловая близость вопроса и вопроса разъяснения (если подключены эмбеддинги): перефраз без общих слов."""
        if self.ix.dense is None:
            return 0.0
        if self._nvec.get(n["id"], ("",))[0] != n["question"]:
            self._nvec[n["id"]] = (n["question"], self.ix.dense.embed([self.ix.dense.q_prefix + n["question"]])[0])
        if self._nvec.get("?", ("",))[0] != question:
            self._nvec["?"] = (question, self.ix.dense.embed([self.ix.dense.q_prefix + question])[0])
        return float(self._nvec[n["id"]][1] @ self._nvec["?"][1])

    def _similar(self, question, n):
        """Сходство вопроса с вопросом разъяснения: доля общих слов с ОБЕИХ сторон, слова взвешены по редкости.

        Доля от меньшего из двух вопросов тут не годится: «Кто согласует смету?» целиком входит в «Можно ли согласовать
        смету задним числом?», но это другой вопрос. Разный тип вопроса («кто» и «можно ли») — тоже другой вопрос.
        Название подразделения — не суть вопроса и в сходство не входит.
        """
        ta, tb = ((rules.qtype(rules.norm(x)) or [None])[0] for x in (question, n["question"]))
        if ta and tb and ta != tb:
            return 0.0
        qs, ns = set(tokens(self._content(question))), set(tokens(self._content(n["question"])))
        w = lambda t: self.ix.idf.get(t, self.ix.max_idf)
        common = sum(map(w, qs & ns))
        lex = min(common / (sum(map(w, qs)) or 1.0), common / (sum(map(w, ns)) or 1.0))
        # перефраз без общих слов — по смыслу
        if lex < self.cfg["note_overlap"] and qs & ns and self.cfg.get("note_sim"):
            sim = self._note_sim(question, n)
            if sim >= self.cfg["note_sim"]:
                return max(lex, self.cfg["note_overlap"])
        return lex

    def _note(self, st, question, unit, tr, strong=True, allowed=None):
        """Разъяснение службы качества на этот вопрос — ответ эксперта, он показывается первым.

        strong=True — до поиска по регламентам: только почти тот же вопрос. Тогда разъяснение показывается первым как ответ
        эксперта именно на это, а текст пункта — следом: разъяснение дополняет регламент и не отменяет его, расхождение
        с названным в нём пунктом помечается (заказчик, встреча 27.11). Похожий, но другой вопрос сначала идёт
        в регламенты (иначе «Кто согласует смету?» получил бы ответ на «Можно ли согласовать смету задним числом?»),
        а разъяснение показывается рядом с пунктом как практика. strong=False — регламенты ответа не дали: достаточно
        похожего вопроса, иначе служба качества получит тот же вопрос второй раз.
        """
        need, best = self.cfg.get("note_strong", 0.8) if strong else self.cfg["note_overlap"], None
        for n in self.db.all("select * from notes where status in ('active','review') order by ts desc"):
            if n["unit"] and unit and n["unit"] != unit:
                continue
            docs = {self.ix.by_id[i]["doc"] for i in json.loads(n["clauses"] or "[]") if i in self.ix.by_id}
            if allowed is not None and docs - set(allowed):  # разъяснение к документу, закрытому для сотрудника
                continue
            ov = self._similar(question, n)
            if ov >= need and (not best or ov > best[0]):
                best = (ov, n)
        if not best:
            if strong:
                tr.append("Разъяснения службы качества на такой же вопрос нет")
            return None
        n = best[1]
        if n["status"] == "review":
            tr.append(f"Разъяснение №{n['id']} на перепроверке: изменился связанный пункт регламента → не использую")
            return None
        n["uses"] += 1
        self.db.q("update notes set uses=? where id=?", n["uses"], n["id"])
        tr.append(
            f"Найдено разъяснение службы качества №{n['id']} (совпадение вопроса {best[0]:.0%}), использовано {n['uses']} раз"
        )
        if n["uses"] >= self.cfg["propose_after"] and not n["proposed"] and not self.dry:
            tid = loop.propose(self.db, self.cfg, self.ix, n)
            tr.append(f"Вопрос задают часто → службе качества отправлено предложение дополнить регламент ({tid})")
        cl = [self.ix.by_id[i] for i in json.loads(n["clauses"] or "[]") if i in self.ix.by_id]
        when = time.strftime("%d.%m.%Y", time.localtime(n["ts"]))
        scope = f" Относится к: {self.name(n['unit'])}." if n["unit"] else " Относится ко всем подразделениям."
        st["pending"] = {
            "type": "answer",
            "question": question,
            "units": [],
            "extra": [rules.QA, rules.FLAG],
            "cites": [c["id"] for c in cl],
        }
        norm = lambda x: re.sub(r"\W+", " ", rules.norm(x)).strip()
        same = norm(n["question"]) == norm(question)
        lead = "" if same else f"Похожий вопрос уже разбирала служба качества: «{n['question']}»\n\n"
        explicit = (n.get("link") or "auto") == "explicit" and cl
        warn = ""
        if explicit:  # служба качества сама назвала пункт: её ответ первым, текст пункта — следом
            tr.append(f"Разъяснение привязано к {cl[0]['ref']} → показываю разъяснение первым, пункт — следом")
            warn = loop.conflict_note(verify.contradicts(n["answer"], cl[:1]))
            if warn:
                tr.append(f"Разъяснение расходится с {cl[0]['ref']} → предупреждаю: действует регламент")
            norm_text = (
                f"\n\nТекст пункта, к которому относится разъяснение, — {cl[0]['doc_title']}, {cl[0]['ref']}:\n"
                f"«{self._cut(cl[0]['text'], 400)}»\n{warn or PRIORITY}"
            )
        else:
            norm_text = "\n\nВ тексте регламентов этого ответа нет — это практика применения."
        clarification = f"Разъяснение службы качества от {when} ({n['author']}):\n«{n['answer']}»{scope}"
        if explicit and warn:
            # Разъяснение расходится с пунктом: первым — пункт как действующее правило, разъяснение — следом,
            # с предупреждением (заказчик, встреча 27.11: показать оба источника и предупредить о расхождении)
            body = (
                f"Действует пункт регламента — {cl[0]['doc_title']}, {cl[0]['ref']}:\n«{self._cut(cl[0]['text'], 400)}»"
                f"\n\n{clarification}\n{warn}"
            )
        else:
            body = f"{clarification}{norm_text}"
        return {
            "decision": "practice",
            "note": n["id"],
            "question": question,
            "mode": "practice",
            "practice_first": bool(explicit and not warn),
            # источник показываем, только если служба качества сама назвала пункт; ближайшие пункты — не источник
            "citations": [self._cit(c) for c in cl[:2]] if explicit else [],
            "options": [rules.QA_OPTION, rules.FLAG_OPTION],
            "text": f"{lead}{body}" + ("" if same else " Если ваш случай другой — нажмите «Спросить службу качества»."),
        }

    def _practice(self, clause_ids, unit, question):
        """Практика рядом с нормой: разъяснения службы качества, привязанные к процитированным пунктам.

        Заказчик сравнил регламенты с законами, а ответы службы качества — с судебной практикой при них.
        Разъяснение, привязанное автоматически (служба качества не назвала пункт), показываем только на близкий вопрос.
        """
        qs, out = set(tokens(self._content(question))), []
        for n in self.db.all("select * from notes where status='active' order by ts desc"):
            if (n["unit"] and unit and n["unit"] != unit) or not set(json.loads(n["clauses"] or "[]")) & set(
                clause_ids
            ):
                continue
            if (n.get("link") or "auto") == "explicit" or len(qs & set(tokens(self._content(n["question"])))) >= 2:
                out.append(
                    {
                        "id": n["id"],
                        "question": n["question"],
                        "answer": n["answer"],
                        "author": n["author"],
                        "date": time.strftime("%d.%m.%Y", time.localtime(n["ts"])),
                        # с пунктом сверяем только ответ, где служба качества сама его назвала
                        "clauses": [
                            i
                            for i in json.loads(n["clauses"] or "[]")
                            if i in self.ix.by_id and (n.get("link") or "auto") == "explicit"
                        ],
                    }
                )
        return out[:2]
