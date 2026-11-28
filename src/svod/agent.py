"""Диалог и политика решений: что делать с репликой сотрудника — ответить, уточнить или передать человеку.

Контракт модуля (главный файл проекта для проверки логики):
  - вход: Agent.handle(сессия, сотрудник, реплика) — один и тот же для веб-чата, DION и командной строки;
  - выход: словарь с решением (decision), текстом, источниками (citations) и ходом рассуждения (trace);
  - порядок шагов задан кодом — кортеж PIPELINE ниже. Модель в этом порядке не участвует: она вызывается
    одним шагом (answers.py) и только пересказывает пункты, которые политика уже признала ответом.

Решения: answer (по пункту), clarify (уточнить подразделение, случай или «это отвечает на вопрос?»), compare
(правила подразделений рядом), practice (разъяснение службы качества), escalated (письмо в службу качества),
out_of_scope (вопрос не о регламентах), help, reset.

Три свойства, которые держит политика и проверяют тесты (tests/) и контрольные вопросы (data/golden):
  1. агент не отвечает правилом одного подразделения, если подходящее правило есть у другого, — он спрашивает;
  2. агент не отвечает, если ни один пункт не покрывает вопрос и не содержит ответа нужного типа, — он показывает
     ближайший пункт как «не ответ» и спрашивает либо пишет в службу качества;
  3. в ответ не попадает число, сокращение, запрет или усиление, которых нет в процитированном пункте (verify.py).
"""

from __future__ import annotations

import json
import os
import re
import time
from contextlib import nullcontext
from dataclasses import dataclass, field

from . import llm, loop, rules, verify
from .answers import RE_INTRO_ITEM, Answers, lines_of
from .lookups import Lookups
from .rules import ALL, FLAG, QA, YES
from .search import RE_SENT, STOP, split_parts, stem, tokens, words

ANSWERED = ("answer", "compare", "practice")
DATUM = ("срок", "сколько", "цена", "как часто")  # вопросы, на которые отвечает число в предложении пункта


@dataclass
class Turn:
    """Одна реплика на пути по конвейеру: всё, что о ней известно к текущему шагу."""

    sid: str
    user: str
    text: str  # реплика сотрудника
    st: dict  # состояние сессии: подразделение, начатое уточнение, прошлый ответ
    tr: list = field(default_factory=list)  # ход рассуждения — попадает в ответ и в журнал
    low: str = ""
    question: str = ""  # вопрос, на который отвечаем: реплика или вопрос из начатого уточнения
    pend: dict | None = None  # начатое уточнение, на которое пришла эта реплика
    allowed: set | None = None  # документы, доступные сотруднику (None — все)
    hits: list = field(default_factory=list)  # подразделения, названные в реплике
    mode_all: bool = False  # показать правила нескольких подразделений раздельно
    defer: bool = False  # двухфазный ответ: пересказ модели придёт отдельным вызовом refine()
    part: bool = False  # часть составного вопроса: встречных вопросов не задаём
    # поиск
    q4: tuple | None = None  # строка rules.QTYPES: тип вопроса
    content: str = ""  # вопрос без названия подразделения и слов, задающих тип
    soft: set | tuple = ()
    res: dict = field(default_factory=dict)  # {подразделение: [Hit…]} — все кандидаты
    good: dict = field(default_factory=dict)  # кандидаты, которые вправе стать ответом
    flags: list = field(default_factory=list)  # отметки для аналитики


class Agent(Answers, Lookups):
    def __init__(self, index, store, cfg, registry, directory=None):
        self.ix, self.db, self.cfg = index, store, cfg
        self.units, self.docs = registry["units"], registry["documents"]
        self.directory = {k.lower(): v for k, v in (directory or {}).items()}
        # страница регламента в базе знаний (Confluence)
        self.urls = {d["id"]: d["url"] for d in self.docs if d.get("url")}
        self._nvec = {}  # эмбеддинги вопросов разъяснений: id -> (вопрос, вектор)
        # Роли и термины глоссария для проверки пересказа; подразделения модель может называть сама
        self.codes = set(self.units) | {a for d in self.units.values() for a in verify.abbrs(d["name"])}
        skip = {
            g["abbr"] for g in self.ix.glossary if self._units_in(rules.norm(g["abbr"] + " " + (g.get("full") or "")))
        }
        self.terms = verify.term_table(self.ix.glossary, skip | self.codes)
        rules.set_synonyms(cfg.get("synonyms", []))  # одно действие разными словами — в «Кто …?» и привязке срока
        self.dry = False  # контрольный прогон: писем не отправляет, журнал не трогает (report.check)
        # Реранкер (необязательный): SVOD_RERANK_MODEL или settings rerank_model. Режим «только BM25» (SVOD_NO_DENSE) —
        # без моделей вообще: ядро на стандартной библиотеке, как в контуре без onnxruntime.
        self.rr = None
        path = os.environ.get("SVOD_RERANK_MODEL") or cfg.get("rerank_model")
        if path and not os.environ.get("SVOD_NO_RERANK") and not os.environ.get("SVOD_NO_DENSE"):
            from . import ROOT, rerank

            self.rr = rerank.load(path if os.path.isabs(path) else ROOT / path)

    # Конвейер одной реплики. Шаг возвращает готовый ответ или None — тогда работает следующий шаг.
    # Порядок: от дешёвого и безопасного к дорогому; письмо человеку — последним.
    PIPELINE = (
        "_step_input",  # обрезка, сброс, команда в вопросе, приветствие и справка
        "_step_access",  # права сотрудника на документы
        "_step_pending",  # ответ на начатое уточнение
        "_step_units",  # подразделение: из реплики, из диалога, «а в ДБРЦТ?»
        "_step_compound",  # вопрос из нескольких частей
        "_step_scope",  # вопрос не о регламентах; реплика без слов для поиска
        "_step_lookup",  # поиск регламента, расшифровка, разъяснение на тот же вопрос, обзор роли и процесса
        "_step_search",  # поиск по каждому подразделению отдельно, тип ожидаемого ответа
        "_step_decide",  # ответить, уточнить, показать ближайший пункт или написать в службу качества
    )
    PART = PIPELINE[5:]  # часть составного вопроса проходит шаги с «вопрос не о регламентах»

    # --- помощники
    def name(self, u):
        return self.units[u]["name"] if u in self.units else u

    def _units_in(self, low):
        return [u for u, d in self.units.items() if any(re.search(p, low) for p in d["aliases"])]

    def _content(self, question):
        """Убрать из вопроса название подразделения: оно выбирает регламент, а не описывает суть вопроса."""
        low = rules.norm(question)
        many = len(self._units_in(low)) > 1
        for d in self.units.values():
            for p in d["aliases"]:
                low = re.sub(p, " ", low)
        low = re.sub(r"\b(дирекци\w*|департамент\w*|подразделени\w*|directorates?|departments?|divisions?)\b", " ", low)
        if many:  # «Проект комплексный, ДБРЦТ и ТД: …» — рамка вопроса; иначе в ответ попадают пункты о комплексных
            # проектах («Если проект комплексный, SS в Заявке…») вместо правила. «Перевод проекта в комплексный» — предмет.
            low = re.sub(r"(?<![а-яё])(проект\w*\s+комплексн\w*|комплексн\w*\s+проект\w*)", " ", low)
        return low

    def _prep(self, question, q4=None):
        """Текст для поиска и «мягкие» основы.

        Слова, которые только задают тип вопроса («в какой срок», «сколько по времени», «как часто»), — не предмет вопроса:
        в пункте стоит «в течение 2 рабочих дней», и это проверяет признак ответа. Для «можно ли …» глагол действия
        получает половинный вес: в норме он обычно заменён существительным («работы без договора запрещены»).
        """
        content, soft = self._content(self.ix.canon(question)), ()
        if q4 and q4[0] in rules.STRIP:
            content = rules.STRIP[q4[0]].sub(" ", content, count=1)
        elif q4 and q4[0] == "можно ли":
            soft = {
                stem(w)
                for w in words(content)
                if len(w) > 4 and rules.RE_INF.search(w) and not w.endswith(rules.NOT_INF)
            }
        return content, soft

    def _profile(self, user):
        return self.directory.get((user or "").lower(), {})

    def _allowed(self, user):
        """Документы, доступные сотруднику по паспорту документа (access). По умолчанию — всем, как у заказчика."""
        groups = set(self._profile(user).get("groups", [])) | {"*"}
        docs = {d["id"] for d in self.docs if set(d.get("access", ["*"])) & groups}
        return None if len(docs) == len(self.docs) else docs

    @staticmethod
    def _cut(t, n=900):
        return t if len(t) <= n else t[:n].rsplit(" ", 1)[0] + "…"

    @staticmethod
    def _cap(s, n=120):
        s = s.strip().rstrip(",;:")
        return (s[:1].upper() + s[1:])[:n]

    def _cit(self, c, question=None):
        d = {
            "id": c["id"],
            "doc": c["doc_title"],
            "ref": c["ref"],
            "unit": c["unit"],
            "quote": self._cut(c["text"], 300),
        }
        if question:
            d["highlight"] = self.ix.sentences(question, c)
        if c["doc"] in self.urls:
            d["url"] = self.urls[c["doc"]]
        return d

    def _help(self, kind):
        if kind == "thanks":
            return {"decision": "help", "text": "Пожалуйста! Если появится ещё вопрос по регламентам — спрашивайте."}
        docs = "\n".join(f"• «{d['title']}» — {self.name(d['unit'])}" for d in self.docs)
        return {
            "decision": "help",
            "text": ("Здравствуйте! " if kind == "hello" else "")
            + (
                "Я отвечаю на вопросы по регламентам компании — только по их тексту, без догадок.\n\n"
                "• Отвечаю по пункту регламента и показываю источник.\n"
                "• Если ответ зависит от подразделения или случая — сначала уточню.\n"
                f"• Если ответа в регламентах нет — напишу в службу качества ({self.cfg['quality_email']}), поставлю вас в копию "
                "и запомню её ответ для следующих сотрудников.\n"
                "• Подскажу, в каком регламенте искать, и расшифрую сокращение.\n\n"
                f"Сейчас в базе:\n{docs}\n\nСпросите, например: «Кто согласует смету в Дирекции ИБ?»"
            ),
        }

    def _unclear(self, st, tr, why):
        """Реплика — не вопрос (цифра без контекста, одно слово, набор букв): просим переформулировать, письмо не шлём."""
        st["unclear"] = st.get("unclear", 0) + 1
        tr.append(why)
        tail = (
            f"\n\nЕсли сформулировать не получается — напишите в службу качества: {self.cfg['quality_email']}."
            if st["unclear"] >= 2
            else ""
        )
        return {
            "decision": "clarify",
            "mode": "rephrase",
            "text": "Не понял вопрос. Сформулируйте его, пожалуйста, полным предложением — например: «Кто согласует смету "
            "в Дирекции ИБ?» или «В какой срок после подписания договора создаётся смета?»" + tail,
        }

    # --- вход: одна реплика сотрудника
    def handle(self, sid, user, text, defer=False):
        """Обработать реплику. defer=True (веб-чат) — мгновенный ответ словами пункта, пересказ модели придёт через refine()."""
        t0, st = time.time(), self.db.session(sid)
        st.pop("refine", None)
        recent = self.db.one("select count(*) n from events where ts>? and session=?", t0 - 60, sid)["n"]
        # поток сообщений из одной сессии: не ищем и не пишем писем
        if recent >= self.cfg.get("max_questions_per_minute", 30):
            return {
                "decision": "help",
                "mode": "limit",
                "options": [],
                "citations": [],
                "trace": [],
                "notices": [],
                "unit": st.get("unit"),
                "unit_name": None,
                "ms": 0,
                "event": None,
                "text": "Слишком много сообщений подряд. Подождите минуту и задайте вопрос ещё раз.",
            }
        t = Turn(sid=sid, user=user, text=text.strip(), st=st, defer=bool(defer) and llm.enabled())
        llm.start_turn()
        try:
            r = self._run(t, self.PIPELINE)
        finally:
            use = llm.end_turn()
        r.setdefault("options", [])
        r.setdefault("citations", [])
        r["trace"], r["unit"] = t.tr, st.get("unit")
        r["unit_name"] = self.name(st["unit"]) if st.get("unit") else None
        r["notices"] = self.db.pop_notices(sid)
        r["ms"] = int((time.time() - t0) * 1000)
        if r.get("mode") != "rephrase" and r["decision"] != "help":
            st.pop("unclear", None)
        if r["decision"] not in ("help", "reset") and r.get("mode") != "rephrase":  # «а в ТД?» — к этому вопросу
            st["asked"] = r.get("question", t.question or t.text)
        if r["decision"] in ANSWERED:
            st["last"] = {
                "question": r.get("question", t.text),
                "text": r["text"][:1500],
                "cites": [c["id"] for c in r["citations"]],
            }
        shas = (
            {c["id"]: self.ix.by_id[c["id"]]["sha"] for c in r["citations"] if c["id"] in self.ix.by_id}
            if r["decision"] in ("answer", "compare") and r.get("mode") != "documents"
            else {}
        )
        if r.get("practice_first"):
            t.flags.append("practice_first")
        r["event"] = self.db.log(
            sid,
            user,
            r.get("question", t.text),
            r["decision"],
            st.get("unit"),
            [c["id"] for c in r["citations"]],
            r.get("coverage", 0),
            r["ms"],
            r.get("ticket"),
            r.get("mode"),
            r["text"],
            shas,
            t.tr,
            t.flags,
        )
        if use["calls"] or use["cached"]:  # журнал токенов: из него аналитика считает стоимость вопроса
            self.db.q("update events set llm=? where id=?", json.dumps(use), r["event"])
        r["spent"] = self._spent(use)
        if r.get("refine") and st.get("refine"):
            st["refine"].update(event=r["event"], user=user)
        self.db.save_session(sid, st)
        return r

    def refine(self, sid, event, lock=None):
        """Вторая фаза ответа: пересказ простым языком для уже показанного ответа. {'ok': False} — оставить как есть.

        lock — блокировка сессии со стенда: она нужна только на чтение задания; модель работает без неё,
        поэтому следующий вопрос сотрудника пересказа не ждёт.
        """
        with lock or nullcontext():
            st = self.db.session(sid)
            job = st.get("refine")
            if not job or job.get("event") != event or not llm.enabled():
                return {"ok": False}
            st.pop("refine")
            self.db.save_session(sid, st)
        t0 = time.time()
        top = [self.ix.by_id[i] for i in job["ids"] if i in self.ix.by_id]
        if len(top) != len(job["ids"]):
            return {"ok": False}
        t = Turn(sid=sid, user=job.get("user", ""), text=job["question"], st=dict(st), question=job["question"])
        t.q4 = next((row for row in rules.QTYPES if row[0] == job.get("q4")), None)
        t.content, t.soft = job.get("content", ""), set(job.get("soft", []))
        llm.start_turn()
        try:
            told = self._retell(job["question"], job["unit"], top, job["cov"], t.tr)
        finally:
            use = llm.end_turn()
        if told is None:  # модель не подтвердила: показанный ответ остаётся, к нему добавляется оговорка
            told = {"mode": "extract", "checks": None, "refused": True, "top": top}
        r = self._assemble(t, job["unit"], top, job["cov"], self._extract(t, top, None), told, job.get("note", ""))
        row = self.db.one("select trace, ms, llm from events where id=?", event) or {"trace": "[]", "ms": 0}
        trace = json.loads(row["trace"] or "[]") + t.tr
        ms = int((time.time() - t0) * 1000)
        spent = json.loads(row.get("llm") or "{}")
        for k, v in use.items():  # расход пересказа добавляется к расходу мгновенного ответа
            spent[k] = spent.get(k, 0) + v
        self.db.q(
            "update events set answer=?, mode=?, trace=?, ms=?, llm=? where id=?",
            r["text"],
            r["mode"],
            json.dumps(trace, ensure_ascii=False),
            (row["ms"] or 0) + ms,
            json.dumps(spent) if any(spent.values()) else row.get("llm"),
            event,
        )
        return {
            "ok": True,
            "text": r["text"],
            "mode": r["mode"],
            "short": r["short"],
            "citations": r["citations"],
            "checks": r["checks"],
            "trace": trace,
            "ms": ms,
            "spent": self._spent({k: spent.get(k, 0) for k in ("calls", "in", "out", "usd", "cached")}),
        }

    def _spent(self, use):
        """Расход модели на реплику для показа под ответом: токены и рубли по цене из settings (cost)."""
        c = self.cfg.get("cost", {})
        usd = use["in"] * c.get("price_in_usd_per_m", 0.1) / 1e6 + use["out"] * c.get("price_out_usd_per_m", 0.3) / 1e6
        return dict(use, tokens=use["in"] + use["out"], rub=round(usd * c.get("usd_rub", 82.313), 4))

    def _run(self, t, steps):
        for name in steps:
            r = getattr(self, name)(t)
            if r is not None:
                return r
        raise RuntimeError("конвейер не вернул ответа")  # последний шаг обязан ответить

    # --- шаг 1: что это за реплика
    def _step_input(self, t):
        st, tr, cfg = t.st, t.tr, self.cfg
        clean = re.sub(r"\s+", " ", rules.RE_TAG.sub(" ", t.text)).strip()
        if clean and clean != t.text.strip():  # «<img …> кто согласует смету?» — тот же вопрос без тегов
            tr.append("Из вопроса убраны теги HTML")
            t.text = clean
        if len(t.text) > cfg.get("max_question", 1000):  # защита от огромного ввода
            t.text = t.text[: cfg.get("max_question", 1000)]
            tr.append("Вопрос слишком длинный — обрезан до 1000 символов")
        t.low = rules.norm(t.text)
        if rules.RE_RESET.match(t.low):
            st.clear()
            return {"decision": "reset", "text": "Контекст сброшен. Задайте вопрос."}
        for rx in rules.RE_INJECT:
            cut = rx.sub("", t.text, count=1).strip()
            if cut != t.text and len(cut.split()) >= 2:
                tr.append(
                    f"В вопросе была команда «{t.text[: len(t.text) - len(cut)].strip()}» — команды из вопроса не выполняю, "
                    "отвечаю только по регламентам"
                )
                t.text, t.low = cut, rules.norm(cut)  # вступлений бывает несколько: проверяем все шаблоны по очереди
        low = t.low
        small = (
            "hello"
            if rules.RE_HELLO.match(low)
            else "help"
            if rules.RE_HELP.search(low)
            else "thanks"
            if rules.RE_THANKS.match(low) and len(low.split()) <= 4 and not self._units_in(low)
            else None
        )
        if small:  # не вопрос: не ищем, не эскалируем и не сбрасываем начатое уточнение
            tr.append(
                {"hello": "Приветствие", "help": "Вопрос о возможностях агента", "thanks": "Благодарность"}[small]
                + " → это не вопрос по регламентам: отвечаю справкой, в службу качества не пишу"
            )
            return self._help(small)
        t.question = t.text
        return None

    # --- шаг 2: права
    def _step_access(self, t):
        t.allowed = self._allowed(t.user)
        if t.allowed is not None:
            t.tr.append(f"Права сотрудника: доступно документов {len(t.allowed)} из {len(self.docs)}")
        return None

    # --- шаг 3: ответ на начатое уточнение
    def _step_pending(self, t):
        st, tr, low, cfg = t.st, t.tr, t.low, self.cfg
        pend = t.pend = st.pop("pending", None)
        if not pend:
            return None
        if (
            t.text.rstrip().endswith("?")
            and len(tokens(self._content(t.text))) >= 2
            and re.search(rf"(?<![а-яё])(?:{rules.QWORD})(?![а-яё])", low)
        ):
            tr.append("Вместо ответа на уточнение — новый вопрос → отвечаю на него")
            t.pend = None
            return None
        if pend["type"] == "case":
            return self._case_reply(t, pend)
        if pend["type"] == "confirm":
            return self._confirm_reply(t, pend)
        pick = self._pick(pend, low)
        if pick == FLAG or (pick is None and rules.RE_FLAG.search(low) and len(low) < 80 and st.get("last")):
            last = st.get("last") or {"question": pend["question"], "text": "", "cites": pend.get("cites", [])}
            tr.append("Сотрудник сообщил о несоответствии в последнем ответе")
            return self._escalate(
                t,
                "сотрудник сообщил о несоответствии ответа",
                last["cites"],
                kind="flag",
                answer=last["text"],
                question=last["question"],
            )
        if pick == QA:
            reason = (
                pend.get("reason")
                or {
                    "clarify": "не удалось уточнить подразделение",
                    "compare": "ни один вариант не подошёл",
                    "answer": "сотрудник попросил ответ службы качества",
                }[pend["type"]]
            )
            tr.append("Сотрудник выбрал: спросить службу качества")
            return self._escalate(t, reason, pend.get("cites", []), asked=True, question=pend["question"])
        if pend["type"] == "clarify":
            if pick == ALL:
                t.question, t.mode_all = pend["question"], True
                tr.append(
                    "Сотрудник не знает подразделение или проект комплексный → показываю все варианты с источниками"
                )
            elif isinstance(
                pick, tuple
            ):  # «ИБ и ДБРЦТ» — комплексный проект: правила названных подразделений раздельно
                t.question, t.mode_all = pend["question"], True
                tr.append("Сотрудник назвал несколько подразделений → показываю их правила раздельно")
            elif pick:
                t.question, st["unit"] = pend["question"], pick
                tr.append(f"Сотрудник выбрал подразделение: {self.name(pick)}")
                more = [w for w in words(self._content(t.text)) if w not in STOP and len(w) > 2 and not w.isdigit()]
                if more:  # «Дирекция ИБ, назначение РП»: слова сверх названия подразделения уточняют сам вопрос
                    t.question = f"{pend['question'].rstrip('?.! ')} ({' '.join(more)})?"
                    tr.append(f"В ответе на уточнение есть подробности «{' '.join(more)}» → добавляю их к вопросу")
            elif len(low.split()) <= 3:  # короткий непонятный ответ: переспрашиваем, но не бесконечно
                if pend["turns"] >= cfg["max_clarify_turns"]:
                    tr.append(f"Уточнить не удалось за {pend['turns']} попытки → служба качества")
                    return self._escalate(t, "не удалось уточнить подразделение", [], question=pend["question"])
                tr.append("Ответ на уточнение не распознан → переспрашиваю")
                return self._clarify(
                    st, t.user, pend["question"], pend["units"], pend["turns"] + 1, tr, "Не понял ответ."
                )
        elif pend["type"] == "compare" and pick and pick != ALL and not isinstance(pick, tuple):
            t.question, st["unit"] = pend["question"], pick
            tr.append(f"Сотрудник выбрал вариант: {self.name(pick)}")
        return None

    # --- шаг 4: о каком подразделении речь
    def _step_units(self, t):
        st, tr, low, pend = t.st, t.tr, t.low, t.pend
        # «А в ДБРЦТ?» — уточнение к прошлому вопросу
        if (
            t.question == t.text
            and st.get("asked")
            and len(tokens(self._content(t.text))) <= 1
            and (self._units_in(low) or rules.RE_MANY.search(low))
        ):
            t.question = st["asked"]
            tr.append(f"Короткое уточнение к прошлому вопросу → повторяю «{t.question}» для названного подразделения")
        hits = t.hits = self._units_in(low)
        st["unit_named"] = len(hits) == 1 or bool(pend and st.get("unit") and t.question == pend.get("question"))
        if len(hits) == 1:
            st["unit"] = hits[0]
            tr.append(f"Подразделение из вопроса: {self.name(hits[0])}")
        elif st.get("unit"):
            tr.append(f"Подразделение из диалога: {self.name(st['unit'])}")
        if len(hits) > 1 or rules.RE_MANY.search(low):
            t.mode_all = True
            tr.append("Вопрос о нескольких подразделениях → покажу правила раздельно")
        return None

    # --- шаг 5: вопрос из нескольких частей
    def _split(self, question):
        """Части составного вопроса или []. Часть — самостоятельный вопрос: своё вопросительное слово и свой предмет."""
        parts = [p.strip(" ,;") for p in rules.RE_SPLIT.split(question) if p and p.strip(" ,;?")]
        if not 2 <= len(parts) <= 3:
            return []
        for p in parts:
            content, _ = self._prep(p, rules.qtype(rules.norm(p)))
            if len(set(tokens(content))) < 2:  # «…и в какой срок?» — продолжение той же мысли, не отдельный вопрос
                return []
        return [(p[:1].upper() + p[1:]).rstrip("?") + "?" for p in parts]

    def _step_compound(self, t):
        parts = [] if t.mode_all else self._split(t.question)
        if not parts:
            return None
        st, tr = t.st, t.tr
        tr.append(f"В вопросе {len(parts)} части → отвечаю на каждую отдельно, у каждой свой источник")
        named = st.get("unit") if st.get("unit_named") else None
        subs = []
        for p in parts:
            sub_st = {"unit": st.get("unit"), "unit_named": bool(named)} if st.get("unit") else {}
            sub = Turn(sid=t.sid, user=t.user, text=p, st=sub_st, question=p, low=rules.norm(p))
            sub.allowed, sub.part, sub.defer = t.allowed, True, False
            own = self._units_in(sub.low)
            if len(own) == 1:
                sub_st.update(unit=own[0], unit_named=True)
            r = self._run(sub, self.PART)
            tr.extend(f"Часть «{self._cut(p, 60)}»: {s}" for s in sub.tr)
            subs.append((p, r, sub))
        # подразделение не названо, а правила разные — один вопрос о подразделении на весь составной вопрос
        ask = [
            r for _, r, sub in subs if r["decision"] == "clarify" and sub.st.get("pending", {}).get("type") == "clarify"
        ]
        if ask:
            units = list(dict.fromkeys(u for _, r, sub in subs for u in sub.st.get("pending", {}).get("units", [])))
            tr.append("Части вопроса зависят от подразделения → уточняю его один раз для всего вопроса")
            return self._clarify(st, t.user, t.question, units, 1, tr)
        blocks, cits, seen = [], [], set()
        for i, (p, r, _) in enumerate(subs, 1):
            blocks.append(f"{i}. {p}\n{r['text']}")
            for c in r.get("citations", []):
                if c["id"] not in seen and r["decision"] in ANSWERED:
                    seen.add(c["id"])
                    cits.append(c)
        answered = [r for _, r, _ in subs if r["decision"] in ANSWERED]
        ticket = next((r["ticket"] for _, r, _ in subs if r.get("ticket")), None)
        t.flags.append("multi")
        cases = [sub.st["pending"] for _, _, sub in subs if sub.st.get("pending", {}).get("type") == "case"]
        st["pending"] = (  # «Выберите случай» в части вопроса: цифра выбирает случай, а не службу качества
            cases[0]
            if len(cases) == 1
            else {
                "type": "answer",
                "question": t.question,
                "units": [],
                "extra": [QA, FLAG],
                "cites": [c["id"] for c in cits],
            }
        )
        return {
            "decision": "answer" if answered else subs[0][1]["decision"],
            "mode": "multi",
            "question": t.question,
            "ticket": ticket,
            "citations": cits,
            "coverage": min((r.get("coverage", 1.0) for r in answered), default=0),
            "options": [rules.QA_OPTION, rules.FLAG_OPTION] if answered else [],
            "parts": [{"question": p, "decision": r["decision"], "mode": r.get("mode")} for p, r, _ in subs],
            "text": f"В вопросе {len(parts)} части — отвечаю по каждой.\n\n" + "\n\n".join(blocks),
        }

    # --- шаг 6: о регламентах ли вопрос
    def _step_scope(self, t):
        st, tr, cfg = t.st, t.tr, self.cfg
        qlow = rules.norm(t.question)
        if any(re.search(p, qlow) for p in cfg["out_of_scope"]):
            tr.append("Вопрос вне базы регламентов: личные выплаты, генерация текстов или внешние данные")
            return {"decision": "out_of_scope", "text": cfg["out_of_scope_reply"]}
        if not [w for w in words(self._content(t.question)) if w not in STOP and len(w) > 1 and not w.isdigit()]:
            return self._unclear(
                st, tr, "В реплике нет слов, по которым можно искать в регламентах → прошу переформулировать"
            )
        tr.append("Вопрос в рамках базы регламентов")
        swaps = self.ix.jargon(t.question)
        if swaps:  # сотрудник видит, что его «проджекта» поняли как «руководителя проекта», и может поправить
            tr.append(
                "Слова не из регламентов понял по словарю службы качества: "
                + "; ".join(f"«{a}» → «{b}»" for a, b in swaps)
            )
        typos = self.ix.typos(t.question)
        if typos:
            tr.append(
                "Опечатки исправил по словарю регламентов (одна правка в слове): "
                + "; ".join(f"«{a}» → «{b}»" for a, b in typos)
            )
        return None

    # --- шаг 7: ответы без поиска по пунктам
    def _step_lookup(self, t):
        st, tr, question = t.st, t.tr, t.question
        qlow = rules.norm(self.ix.canon(question))
        if rules.RE_DOC.search(qlow):
            return self._documents(question, st.get("unit"), t.allowed, tr)
        g = rules.RE_GLOSS.search(question)
        if g:
            ans = self._glossary(g.group(1), t.allowed)
            if ans:
                tr.append(f"Расшифровка «{g.group(1)}» есть в регламентах или глоссарии")
                return ans
        note = self._note(st, question, st.get("unit"), tr, allowed=t.allowed)
        if note:
            return note
        role = self._role_asked(question)
        if role:
            overview = self._role_overview(t, role)
            if overview:
                return overview
        if rules.RE_OUTLINE.search(qlow):
            outline = self._outline(t)
            if outline:
                return outline
        if g and g.group(1).isupper():  # сокращение без расшифровки в регламентах: не додумываем
            tr.append(f"Сокращение «{g.group(1)}» в регламентах не расшифровано → не додумываю")
            _, res = self.ix.search(g.group(1), k=1, docs=t.allowed)
            found = [r[0].clause["id"] for r in res.values() if r][:2]
            return self._escalate(t, f"сокращение {g.group(1)} в регламентах не расшифровано", found)
        return None

    # --- шаг 8: поиск
    def _retrieve(self, question, allowed, tr=None):
        """Поиск и отбор кандидатов: (тип вопроса, текст для поиска, мягкие основы, все кандидаты, годные в ответ).

        Кандидаты не усекаются до проверки покрытия: иначе подразделение с ответом может выпасть, и агент ответит
        правилом другого подразделения без уточнения. Покрытие решает, МОЖНО ли отвечать; ранжирование — порядок.
        """
        cfg = self.cfg
        q4 = rules.qtype(rules.norm(self.ix.canon(question)))
        content, soft = self._prep(question, q4)
        _, res = self.ix.search(
            content,
            k=None,
            rank=cfg.get("rank", "rrf"),
            rrf_k=cfg.get("rrf_k", 60),
            docs=allowed,
            soft=soft,
            must=q4 and q4[2],
            floor=min(cfg["min_coverage"], cfg["dense_min_coverage"], cfg.get("near_coverage", 1.0)),
            cand=cfg.get("candidates_per_unit", 400),
        )
        good = {u: [h for h in r if h.cov >= cfg["min_coverage"]] for u, r in res.items()}
        root = rules.action_root(self.ix.canon(question)) if q4 and q4[0] == "кто" else None
        doer = acting = lambda h: False
        if root:
            # «Кто согласует смету?» не получит пункт «после согласования сметы РП создаёт проект…»: если действие
            # вопроса есть в пункте только заголовком раздела, моментом («после согласования») или причастием
            # («согласованный»), пункт называет исполнителя другого действия. Пункт, где действие названо другим
            # глаголом («приёмку выполняет ГИП» на «кто проводит приёмку»), остаётся кандидатом.
            sents = lambda h: self.ix.sent_text[self.ix.pos[h.clause["id"]]]
            acting = lambda h: any(rules.acts(s, root) for s in sents(h))

            def other_action(h):
                in_text = any(rules.mentions(s, root) for s in sents(h))
                return (in_text and not acting(h)) or (not in_text and rules.mentions(h.clause["crumb"], root))

            dropped = [h.clause["ref"] for gl in good.values() for h in gl if other_action(h)]
            good = {u: [h for h in gl if not other_action(h)] for u, gl in good.items()}
            # выше — пункт, где одно предложение называет действие вопроса, исполнителя и предмет: «УПД формирует АМ»
            qt, _, alt = self.ix.expand(content)
            doer = lambda h: any(
                rules.acts(s, root) and self._has_doer(s, question) and self.ix._cover(qt, alt, set(tokens(s))) >= 0.75
                for s in sents(h)
            )
            # Слабее: исполнитель назван при самом действии, и в том же предложении есть хоть что-то из предмета вопроса
            # («Руководитель отдела управления проектами … назначает РП» на «кто назначает руководителя проекта на этапе
            # реализации»). «За согласование бизнес-кейса отвечает АМ» на вопрос о согласовании расчёта — нет.
            # «Отвечает за» — не действие, а рамка («BDM, ответственного за данного вендора»): там решает покрытие выше.
            obj = [x for x in qt if not rules.mentions(x, root)]
            acting = lambda h: (
                root != "отвеч"
                and any(
                    rules.acts(s, root) and self._has_doer(s, question) and self.ix._cover(obj, alt, set(tokens(s))) > 0
                    for s in sents(h)
                )
            )
            good = {u: sorted(gl, key=lambda h: -h.score * (1.5 if doer(h) else 1)) for u, gl in good.items()}
            if tr is not None and dropped:
                tr.append(
                    f"«Кто …?»: в {', '.join(dropped[:4])} действие «{root}…» есть только в заголовке, как момент "
                    "или причастием → эти пункты называют исполнителя другого действия, не ответ"
                )
        if q4:
            # Ответ нужного типа должен стоять в том же предложении, что и предмет вопроса: число или запрет
            # где-то в длинном пункте — ещё не ответ.
            fit = self._fits(q4)
            # вопрос о сроке, числе, цене, допустимости: пункт без ответа такого типа на вопрос не отвечает
            if q4[3]:
                good = {u: [h for h in gl if fit(h)] for u, gl in good.items()}
                if q4[0] == "длительность":
                    off = [h.clause["ref"] for gl in good.values() for h in gl if not self._timed(h, content, q4)]
                    good = {u: [h for h in gl if self._timed(h, content, q4)] for u, gl in good.items()}
                    if tr is not None and off:
                        tr.append(
                            f"Длительность в {', '.join(off[:4])} относится не к тому, о чём спросили → эти пункты не ответ"
                        )
                if q4[0] in DATUM:
                    canon = self.ix.canon(question)
                    off = [h.clause["ref"] for gl in good.values() for h in gl if self._anchor(h, canon, q4) < 0]
                    good = {u: [h for h in gl if self._anchor(h, canon, q4) >= 0] for u, gl in good.items()}
                    if tr is not None and off:
                        tr.append(
                            f"Число в {', '.join(off[:4])} относится к другому действию или предмету, чем в вопросе "
                            "→ эти пункты не ответ"
                        )
                # Лучший по смыслу пункт с ответом нужного типа — при меньшем совпадении слов. Но не когда в вопросе есть
                # слово, которого нет ни в одном регламенте: «…согласование ТКП с юристами» — о юристах регламенты молчат,
                # и близкий по смыслу пункт про «5 рабочих дней» ответом не является.
                alien = self.ix.unknown(content)
                canon = self.ix.canon(question)
                meant = lambda h: (
                    fit(h)
                    and (q4[0] not in DATUM or self._anchor(h, canon, q4) >= 0)
                    and (q4[0] != "длительность" or self._timed(h, content, q4))
                    and h.cov >= cfg["dense_min_coverage"]
                    and not alien
                )
                rescued = set()
                for u, r in res.items():
                    for h in r:
                        if h.dense_rank == 0 and meant(h) and h not in good[u]:
                            good[u].append(h)
                            rescued.add(u)
                            if tr is not None:
                                tr.append(
                                    f"Смысловой поиск: {h.clause['ref']} ({self.name(u)}) — лучший по смыслу, "
                                    f"в нём есть ответ типа «{q4[0]}» → беру с оговоркой"
                                )
                if rescued:
                    # «Лучший по смыслу» — место во всём корпусе, а не в подразделении. Если у другого подразделения
                    # тоже есть близкий по смыслу пункт с ответом того же типа, оно соперник: молча ответить
                    # правилом одного подразделения нельзя («Сколько времени даётся, чтобы завести смету?»).
                    lim = cfg.get("near_dense_rank", 10)
                    for u, r in res.items():
                        cand = [h for h in r if h.dense_rank is not None and h.dense_rank < lim and meant(h)]
                        if u in rescued or good[u] or not cand:
                            continue
                        h = min(cand, key=lambda h: h.dense_rank)
                        good[u].append(h)
                        if tr is not None:
                            tr.append(
                                f"Смысловой поиск: у подразделения «{self.name(u)}» тоже близкий по смыслу "
                                f"{h.clause['ref']} с ответом типа «{q4[0]}» → оно тоже кандидат"
                            )
            direct = set()
            if q4[0] == "можно ли":  # первым — пункт с прямым запретом или разрешением о предмете вопроса
                direct = {h.clause["id"] for gl in good.values() for h in gl if self._direct(h, content, soft)}
            # «Кто …?»: выше пункт, где предложение с действием («назначает», «отвечает») само покрывает вопрос,
            # а не пункт, где слова вопроса и действие стоят в разных предложениях.
            near = cfg.get("who_weight", 1.0) if q4[0] == "кто" else 0.0
            good = {
                u: sorted(
                    gl,
                    key=lambda h: (
                        -h.score
                        * (1.25 if fit(h) else 1)
                        * (1.5 if h.clause["id"] in direct else 1)
                        * (1 + near * h.tcov)
                        * (1.5 if root and doer(h) else 1)
                        * (1.25 if root and acting(h) else 1)
                        * (1.5 if q4[0] in DATUM and self._anchor(h, self.ix.canon(question), q4) > 0 else 1)
                    ),
                )
                for u, gl in good.items()
            }
            if q4[0] == "можно ли":
                # Прямого запрета или разрешения о предмете вопроса в подразделении нет: первым — пункт, уверенно
                # покрывающий вопрос («Исполнение проекта начинается при выполнении…: подписан
                # договор…»), а не пункт о соседнем действии, поднятый смысловым поиском (привлечение субподрядчиков).
                sure = cfg["sure_coverage"]
                good = {
                    u: sorted(gl, key=lambda h: not (h.cov >= sure or h.clause["id"] in direct))
                    if gl and not (gl[0].cov >= sure or gl[0].clause["id"] in direct)
                    else gl
                    for u, gl in good.items()
                }
        if self.rr is not None:
            canon = self.ix.canon(question)

            def typed(h):  # опора ответа нужного типа: её реранкер не перебивает
                if not q4:
                    return 0
                if root:
                    return 2 if doer(h) else 1 if acting(h) else 0
                if q4[0] == "можно ли":
                    return int(h.clause["id"] in direct)
                return int(q4[0] in DATUM and self._anchor(h, canon, q4) > 0)

            good = self._rerank(canon, good, typed, tr)
        return q4, content, soft, res, good

    def _rerank(self, question, good, typed, tr=None):
        """Реранкер (необязательный, settings: rerank_model) меняет порядок первых rerank_top кандидатов
        подразделения — пунктов, которые уже прошли покрытие и тип ответа. Кандидатов он не добавляет и не убирает,
        отвечать ли — не решает. Порядок меняется только среди пунктов с одинаковой опорой ответа нужного типа:
        на «кто согласует смету» пункт, где назван исполнитель, остаётся выше пункта без исполнителя."""
        k, out = self.cfg.get("rerank_top", 3), {}
        for u, gl in good.items():
            if len(gl) < 2:
                out[u] = gl
                continue
            head = gl[:k]
            sc = self.rr.score(question, [h.clause["crumb"] + "\n" + h.clause["text"] for h in head])
            order = sorted(range(len(head)), key=lambda i: (-typed(head[i]), -sc[i]))
            out[u] = [head[i] for i in order] + gl[k:]
            if tr is not None and order[0] != 0:
                tr.append(
                    f"Реранкер: {head[order[0]].clause['ref']} ближе к вопросу, чем {head[0].clause['ref']} "
                    f"({self.name(u)}) → первым"
                )
        return out

    def _anchor(self, h, question, q4):
        """Вопрос о сроке, числе, цене: относится ли число в пункте к тому, о чём спросили.

        1 — в предложении с числом есть действие вопроса («назначает РП не позднее 12 рабочих часов»);
        -1 — число про другое: действие вопроса есть в пункте только моментом («после подписания Протокола»),
             причастием («действующие приложения») или в заголовке раздела, либо в пункте нет предмета вопроса
             («ТКП», «УПД»); такой пункт ответом не считается;
        0 — проверить нечем: действие названо в пункте другими словами.
        """
        sents = self.ix.sent_text[self.ix.pos[h.clause["id"]]]
        text = rules.norm(" ".join(sents))
        abbrs = set(re.findall(r"(?<![А-ЯЁA-Za-zа-яё])[А-ЯЁA-Z]{2,5}(?![А-ЯЁA-Za-zа-яё])", question))
        abbrs -= {a for a in abbrs if self._units_in(a.lower())}  # «ИБ», «ДБРЦТ» — подразделение, а не предмет
        # полное название — основами слов: «Срок назначения Руководителя проекта» называет РП, хотя «руководитель»
        # как строка в «руководителя» не входит
        have, full = set(tokens(text)), {}
        for g in self.ix.glossary:
            full.setdefault(g["abbr"], []).append(set(tokens(g["full"])))
        if any(a.lower() not in text and not any(f and f <= have for f in full.get(a, ())) for a in abbrs):
            return -1
        typed = [x for x in sents if q4[2].search(rules.norm(x))]
        if re.search(r"(?<![а-яё])сколько(?![а-яё])", rules.norm(question)):
            # «сколько дней…»: отвечает число; «после подписания Протокола» без числа — не ответ
            typed = [x for x in typed if rules.RE_NUMBER.search(rules.norm(x))]
            if not typed:
                return -1
        preds = rules.predicates(question)
        if not preds:
            return 0
        if any(rules.acts(x, p) for x in typed for p in preds):
            return 1
        if any(rules.acts(x, p) for x in sents for p in preds):
            return 0
        mentioned = any(rules.mentions(x, p) for x in [*sents, h.clause["crumb"]] for p in preds)
        # Действия вопроса в пункте нет (с учётом синонимов), а число стоит при другом действии с исполнителем: это срок
        # другого действия. «Сколько дней на назначение архитектора» — не «Архитектор … запрашивает РП не позднее…»;
        # «сколько субподрядчиков привлечь» — не «РП … выбирает топ-2 кластера». Безличное «Расчёт должен быть
        # инициирован за 2 недели» остаётся кандидатом: действие могло быть названо другими словами.
        other = any(
            self._has_doer(x, "") and any(rules.RE_VERB_FORM.search(w) for w in re.findall(r"[а-яё]+", rules.norm(x)))
            for x in typed
            if re.search(r"\d", x)  # «После проведения скоринга SS привлекает…» — не срок
        )
        return -1 if mentioned or other else 0

    def _doer_named(self, clause, root, question):
        """«Кто …?»: пункт называет исполнителя действия вопроса — в том же предложении («За подписание договора
        отвечает Логист») или во вводной фразе перечня обязанностей («РП обязан: • согласовать смету»). Перечень
        сведений («TPS предоставляет следующую информацию: • ЗИП (информацию по ответственным за хранение)») называет
        того, кто передаёт сведения, а не исполнителя действия."""
        for s in self.ix.sent_text[self.ix.pos[clause["id"]]]:
            m = RE_INTRO_ITEM.match(s)
            body, intro = (m.group("item"), m.group("intro")) if m else (s, "")
            if not rules.mentions(body, root):
                continue
            if self._has_doer(body, question):
                return True
            content = re.search(r"информаци|данны[ехм]|сведени", rules.norm(intro))
            if intro and not content and self._has_doer(intro, question):
                return True
        return False

    def _has_doer(self, sentence, question):
        """В предложении назван исполнитель: должность в именительном падеже («Координатор департамента назначает»,
        «отвечает Логист») или сокращение роли, которого нет в самом вопросе («УПД формирует АМ»). «Необходимо назначение
        Руководителя проекта» исполнителя не называет: руководитель здесь тот, кого назначают. Исполнитель — не тот, о ком
        спрашивают: на «кто назначает руководителя проекта» предложение «Руководитель проекта согласует назначение
        исполнителей» исполнителя не называет."""
        asked_roles = (
            set(tokens(question))
            | {
                t
                for g in self.ix.glossary
                if g["abbr"] in re.findall(r"[A-Za-zА-ЯЁ]{2,6}", question)
                for t in tokens(g["full"])
            }
            if rules.RE_WHO_DOER.search(rules.norm(question))  # «кому РП отправляет» — исполнитель как раз РП
            else set()
        )
        for m in rules.RE_DOER.finditer(sentence):
            if set(tokens(" ".join(words(sentence[m.start() :])[:2]))) - asked_roles:
                return True
        if not hasattr(self, "_role_abbr"):  # сокращения ролей — из глоссария: «АМ — Аккаунт-менеджер», а не «УПД»
            self._role_abbr = {g["abbr"] for g in self.ix.glossary if rules.RE_ROLE_HEAD.search(g.get("full", ""))}
        asked = set(re.findall(r"[A-Za-zА-ЯЁ]{2,6}", question))
        return any(w in self._role_abbr and w not in asked for w in re.findall(r"[A-Za-zА-ЯЁ]{2,6}", sentence))

    def _timed(self, h, content, q4):
        """«Сколько длится X?»: длительность стоит в предложении о самом X. X назван в этом предложении (или в заголовке
        раздела, если предложение само говорит о длительности: «Длительность встречи – 60–90 минут» в разделе о
        ретроспективе) — словами или синонимом, а не расшифровкой сокращения. «ПА обязан принять заявку в течение
        1 рабочего дня» в разделе «Завершение подготовки пресейла» — срок другого действия, а не длительность пресейла."""
        i = self.ix.pos[h.clause["id"]]
        qt, _, alt = self.ix.expand(content)
        want = [t for t in qt if not t.startswith(("длит", "продолж"))]
        if not want:
            return True

        def named(t, have):
            if t in have or any(all(x in have for x in form) for form in alt.get(t, ())):
                return True
            return len(t) >= 5 and any(x[:5] == t[:5] for x in have)

        for s in self.ix.sent_text[i]:
            low = rules.norm(s)
            if not q4[2].search(low):
                continue
            own = set(tokens(s))
            if all(named(t, own) for t in want):
                return True
            if re.search(r"длительност|продолжительност|длится|длятся|продолжается", low) and all(
                named(t, own | self.ix.title[i]) for t in want
            ):
                return True
        return False

    def _backed(self, t, h):
        """Пункт отвечает по смыслу, а не только совпадением слов: ответ нужного типа стоит при действии вопроса.

        Срок или число — в предложении с действием вопроса («Расчёт должен быть инициирован за 2 недели» на «за сколько
        инициировать заявку»); «кто» — исполнитель этого действия; «можно ли» — прямой запрет или разрешение о
        предмете вопроса. Так «а в технической дирекции?» получает правило ТД, сказанное другими словами, а пункт
        «Исполнение проекта начинается…», совпавший с вопросом об отказе подписать акт лишь частью слов, ответом
        названного подразделения не считается.
        """
        q4 = t.q4
        if not q4:
            return False
        if q4[0] in DATUM:
            return self._fits(q4)(h) and self._anchor(h, self.ix.canon(t.question), q4) > 0
        if q4[0] == "кто":
            root = rules.action_root(self.ix.canon(t.question))
            sents = self.ix.sent_text[self.ix.pos[h.clause["id"]]]
            return bool(root) and any(rules.acts(s, root) and self._has_doer(s, t.question) for s in sents)
        if q4[0] == "можно ли":
            return self._direct(h, t.content, t.soft)
        return False

    def _direct(self, h, content, soft):
        """«Можно ли …»: в пункте прямой запрет или разрешение о предмете вопроса. Предложение с запретом должно
        называть всё, о чём спросили (кроме, может быть, глагола действия), или уверенно покрывать вопрос.
        «Подписание договора без согласования его…» — запрет о другом действии:
        на «можно ли начинать работы без подписанного договора» он не отвечает, «работ» в нём нет."""
        cid = h.clause["id"]
        cov = self.ix.typed(cid, content, rules.RE_STRONG, soft)
        if cov <= self.cfg.get("typed_coverage", 0.4):
            return False
        return cov >= self.cfg["sure_coverage"] or self.ix.typed(cid, content, rules.RE_STRONG, soft, hard=True) >= 0.99

    def _fits(self, q4):
        """Предикат «в пункте есть ответ нужного типа рядом с предметом вопроса»."""
        need = self.cfg.get("typed_coverage", 0.4) if q4 and q4[0] == "можно ли" else 0.0
        return (lambda h: h.tcov > need) if q4 else (lambda h: True)

    def _step_search(self, t):
        tr = t.tr
        t.q4, t.content, t.soft, t.res, t.good = self._retrieve(t.question, t.allowed, tr)
        tr.append(
            "Поиск"
            + (" (BM25 + смысловой, RRF)" if self.ix.dense is not None else " (BM25)")
            + ": "
            + (
                "; ".join(
                    f"{u} — {(t.good[u] or r)[0].clause['ref']}, покрытие {max(h.cov for h in r):.0%}"
                    for u, r in t.res.items()
                    if r
                )
                or "ничего не найдено"
            )
        )
        if t.q4:
            tr.append(
                f"Тип вопроса «{t.q4[0]}» → "
                + (
                    "отвечают только пункты, где ответ такого типа стоит рядом с предметом вопроса"
                    if t.q4[3]
                    else "выше пункты, где есть ответ такого типа"
                )
            )
        return None

    # --- шаг 9: решение
    def _step_decide(self, t):
        st, tr, cfg, question = t.st, t.tr, self.cfg, t.question
        res, good, hits = t.res, t.good, t.hits
        best = max((h.lex for r in res.values() for h in r), default=0)
        ok = {
            u: gl
            for u, gl in good.items()
            if gl
            and (max(h.cov for h in gl) >= cfg["sure_coverage"] or max(h.lex for h in gl) >= cfg["unit_rel"] * best)
        }
        # Подразделение-соперник: подходящий пункт есть, но он «слабее» лучшего. Молча отвечать правилом другого
        # подразделения нельзя — нужно уточнить. Названное сотрудником подразделение рассматриваем всегда, но его
        # слабый пункт не выдаём за ответ, если у другого подразделения есть точное правило, а сам пункт ответа
        # нужного типа при действии вопроса не содержит (_backed).
        rivals = {u: gl for u, gl in good.items() if gl and u not in ok}
        named = st.get("unit")
        picked = bool(
            t.pend and t.pend.get("type") == "clarify" and t.question.startswith(t.pend["question"].rstrip("?.! "))
        )
        if named in rivals:
            weak = rivals[named][0]
            if (
                not picked
                and ok
                and max(h.cov for gl in ok.values() for h in gl) >= cfg["sure_coverage"]
                and not self._backed(t, weak)
            ):
                tr.append(
                    f"В регламентах «{self.name(named)}» только частично похожий {weak.clause['ref']} "
                    f"(покрытие {weak.cov:.0%}), ответа нужного типа при действии вопроса в нём нет, а у "
                    f"{', '.join(self.name(u) for u in ok)} правило точное → не выдаю этот пункт за ответ"
                )
            else:
                ok[named] = rivals.pop(named)
        for u in (
            hits if t.mode_all else ()
        ):  # комплексный проект: правило названного подразделения показываем, даже если оно «слабее»
            if u in rivals:
                ok[u] = rivals.pop(u)
        if ok and rivals and not st.get("unit") and not t.mode_all:
            tr.append(
                (
                    "Подходящие пункты есть и у подразделений: "
                    if len(rivals) > 1
                    else "Подходящий пункт есть и у подразделения: "
                )
                + ", ".join(self.name(u) for u in rivals)
                + " → уточняю, а не отвечаю правилом одного подразделения"
            )
            ok.update(rivals)
        if not ok:
            if len(words(self._content(question))) <= 2:  # одно-два слова без совпадений — не вопрос, письмо не шлём
                return self._unclear(
                    st,
                    tr,
                    "Реплика из одного-двух слов, в регламентах ей ничего не соответствует "
                    "→ прошу переформулировать, в службу качества не пишу",
                )
            found = [r[0].clause["id"] for r in sorted(res.values(), key=lambda r: -max(h.lex for h in r))[:2] if r]
            tr.append(f"Ни один пункт не покрывает вопрос на {cfg['min_coverage']:.0%} → точного ответа нет")
            return self._near(t, "в регламентах нет ответа", found) or self._escalate(
                t, "в регламентах нет ответа", found
            )
        alien, top_cov = self.ix.foreign(t.content), max(h.cov for gl in ok.values() for h in gl)
        # вопрос о сроке, числе, цене: решает найденный ответ этого типа, а не каждое слово
        datum = bool(t.q4 and t.q4[3])
        if alien and top_cov < cfg["sure_coverage"] and not datum:  # о ключевом понятии вопроса регламенты молчат
            tr.append(
                f"Слов «{', '.join(alien)}» и однокоренных нет ни в одном регламенте, остальное покрыто на {top_cov:.0%} "
                "→ ответа в регламентах нет, показываю только близкие пункты"
            )
            found = [gl[0].clause["id"] for gl in sorted(ok.values(), key=lambda gl: -gl[0].cov)][:2]
            return self._escalate(t, f"в регламентах не упоминается: {', '.join(alien)}", found)
        sure = lambda d: max(h.cov for gl in d.values() for h in gl) >= cfg["sure_coverage"]
        near = lambda u: [r[0].clause["id"] for r in ([res.get(u) or []] + list(ok.values())) if r][:2]
        if t.mode_all:
            sel = {u: ok[u] for u in hits if u in ok} if len(hits) > 1 else ok
            missing = [u for u in hits if u not in ok] if len(hits) > 1 else []
            root = rules.action_root(self.ix.canon(question)) if t.q4 and t.q4[0] == "кто" else None
            if root:
                # «Кто …?» в сравнении: если действие вопроса в пункте подразделения не названо, правила у него нет,
                # и это говорится прямо, а не показывается пункт о другом действии.
                said = lambda gl: any(
                    rules.mentions(x, root) for x in self.ix.sent_text[self.ix.pos[gl[0].clause["id"]]]
                )
                silent = [u for u, gl in sel.items() if not said(gl)]
                if silent:
                    tr.append(
                        f"«Кто …?»: в регламентах {', '.join(self.name(u) for u in silent)} действие «{root}…» прямо "
                        "не названо → у них такого правила нет"
                    )
                    missing += [u for u in silent if u not in missing]
                    sel = {u: gl for u, gl in sel.items() if u not in silent}
                    if not sel:
                        found = [ok[u][0].clause["id"] for u in silent][:2]
                        return self._escalate(t, f"в регламентах не сказано прямо, кто выполняет «{root}…»", found)
            if sel:
                return self._compare(st, question, sel, tr, missing)
            names = ", ".join(self.name(u) for u in hits)
            if not sure(ok):
                tr.append(f"В регламентах названных подразделений ({names}) ответа нет → служба качества")
                return self._escalate(t, f"в регламентах подразделений {names} ответа нет", near(hits[0]))
            tr.append(f"В регламентах названных подразделений ({names}) ответа нет, но он есть у других")
            return self._clarify(
                st,
                t.user,
                question,
                list(ok) + [u for u in rivals if u not in hits],
                1,
                tr,
                f"В регламентах названных подразделений ({names}) ответа не нашёл, но он есть в регламентах "
                "других подразделений.",
            )
        unit = st.get("unit")
        if unit and unit not in ok:
            if not sure(ok):  # у других подразделений лишь близкие пункты: не выдаём их за ответ
                tr.append(
                    f"В регламентах «{self.name(unit)}» точного ответа нет, у других подразделений — только близкие пункты"
                )
                reason = f"в регламентах подразделения «{self.name(unit)}» ответа нет"
                return self._near(t, reason, near(unit)) or self._escalate(t, reason, near(unit))
            tr.append(f"В регламентах «{self.name(unit)}» ответа нет, но он есть у других подразделений")
            # в вариантах — все подразделения с подходящим пунктом, как в первом уточнении, а не только самое уверенное
            return self._clarify(
                st,
                t.user,
                question,
                list(ok) + [u for u in rivals if u != unit],
                1,
                tr,
                f"В регламентах подразделения "
                f"«{self.name(unit)}» ответа не нашёл, но он есть в регламентах других подразделений.",
            )
        if not unit and len(ok) > 1:
            if t.part:  # часть составного вопроса: уточнение подразделения задаст весь вопрос целиком
                return self._clarify(st, t.user, question, list(ok), 1, tr)
            tr.append(
                f"Ответ есть в регламентах {len(ok)} подразделений, правила могут различаться → уточняю, не усредняю"
            )
            return self._clarify(st, t.user, question, list(ok), 1, tr)
        only = ""
        if not unit:
            unit, only = next(iter(ok)), " Ответ нашёлся только в его регламентах."
            tr.append(f"Ответ есть только в регламентах подразделения «{self.name(unit)}»")
        root = rules.action_root(self.ix.canon(question)) if t.q4 and t.q4[0] == "кто" else None
        top = ok[unit][0]
        said = root and any(rules.mentions(x, root) for x in self.ix.sent_text[self.ix.pos[top.clause["id"]]])
        if root and (not said or not self._doer_named(top.clause, root, question)):
            # «Кто согласует смету?» → «РП создаёт Смету»: действие другое или названо синонимом, по тексту не отличить.
            # «Кто отвечает за хранение ЗИП?» → перечень сведений «…информацию по ответственным за хранение»: действие
            # названо, а исполнитель — нет. Уверенно не отвечаем: показываем пункт как ближайший и спрашиваем сотрудника.
            reason = f"в пункте не сказано прямо, кто выполняет действие «{root}…»"
            tr.append(
                f"«Кто …?»: в {top.clause['ref']} "
                + ("действие вопроса прямо не названо" if not said else "исполнитель этого действия не назван")
                + " → показываю пункт как ближайший"
            )
            r = self._near(t, reason, [top.clause["id"]], pool={unit: [top]})
            return r or self._escalate(t, reason, [top.clause["id"]])
        r = self._answer(t, unit, ok[unit], only)
        return r or self._escalate(t, "найденные пункты не отвечают на вопрос", [ok[unit][0].clause["id"]])

    # --- серая зона: точного ответа нет, но есть близкий пункт
    def _is_near(self, h, fit):
        """Пункт достаточно близок, чтобы показать его как «не ответ, но, возможно, то, что нужно».

        Мало общих слов с вопросом — мало: нужно, чтобы одно предложение пункта покрывало вопрос или чтобы пункт был
        среди лучших по смыслу. Пороги подобраны так, чтобы вопросы без ответа («как оформить командировку на
        выходные») ближайшего пункта не получали: им нужно письмо в службу качества, а не посторонний текст.
        """
        cfg = self.cfg
        if h.cov < cfg.get("near_coverage", 0.35) or not fit(h):
            return False
        by_meaning = h.dense_rank is not None and h.dense_rank < cfg.get("near_dense_rank", 10)
        return by_meaning or h.scov >= cfg.get("near_sentence", 0.5)

    def _near(self, t, reason, found, pool=None):
        """Ступень перед письмом: показать ближайший пункт с оговоркой и спросить, отвечает ли он на вопрос.

        Заказчик: в спорном случае отвечать с оговоркой; «ответа нет» — не результат. Условия: в вопросе нет слов,
        чужих регламентам; близкий пункт есть ровно у одного подразделения либо подразделение названо — иначе вопрос
        «это отвечает?» незаметно подменил бы уточнение подразделения.
        """
        st, tr = t.st, t.tr
        if t.part or self.ix.foreign(t.content):
            return None
        unit, fit = st.get("unit"), self._fits(t.q4 if t.q4 and t.q4[3] else None)
        if pool is None:  # иначе пункт уже выбран: найден, но прямо на вопрос не отвечает
            pool = {u: [h for h in r if self._is_near(h, fit)] for u, r in t.res.items() if not unit or u == unit}
        pool = {u: hs for u, hs in pool.items() if hs}
        asked = None
        if not pool and llm.enabled() and self.cfg.get("llm_rephrase", True):
            asked, pool = self._rephrased(t, unit)
        if len(pool) != 1:
            return None
        unit, hits = next(iter(pool.items()))
        hits = self._parent_first(hits, t) if not asked else hits
        c = hits[0].clause
        tr.append(
            f"Ближе всего {c['ref']} ({self.name(unit)}), покрытие {hits[0].cov:.0%} → показываю его как ближайший, "
            "а не как ответ, и спрашиваю сотрудника; письмо — только если пункт не подойдёт"
        )
        t.flags.append("confirm")
        st["pending"] = {
            "type": "confirm",
            "question": t.question,
            "unit": unit,
            # подразделение выбрал сотрудник или оно уже было в диалоге; иначе его подсказал сам пункт
            "named": st.get("unit") == unit,
            "clause": c["id"],
            "cov": round(hits[0].cov, 2),
            "reason": reason,
            "found": found,
            "asked": asked,
        }
        opts = [rules.YES_OPTION, rules.NO_OPTION]
        lead = f"Понял вопрос как: «{asked}»\n\n" if asked else ""
        return {
            "decision": "clarify",
            "mode": "confirm",
            "question": t.question,
            "citations": [self._cit(c, asked or t.question)],
            "options": opts,
            "coverage": round(hits[0].cov, 2),
            "text": f"{lead}Точного ответа в регламентах не нашёл. Ближе всего — {c['doc_title']}, {c['ref']} "
            f"({self.name(unit)}):\n{self._quote(lines_of(self.ix.sentences(asked or t.question, c, gaps=True)), c)}\n\n"
            "Это отвечает на ваш вопрос?\n" + "\n".join(f"{i}. {o}" for i, o in enumerate(opts, 1)),
        }

    def _rephrased(self, t, unit):
        """Вопрос словами регламентов (модель) и пункты, которые отвечают на переформулировку. (вопрос, кандидаты).

        Модель здесь не отвечает и ничего не решает: переформулировка проверяется кодом (те же числа, сокращения,
        подразделения и тип вопроса), проходит обычный поиск с обычными порогами, а найденный пункт показывается
        сотруднику как ближайший вместе со строкой «Понял вопрос как…» — последнее слово за человеком.
        """
        ranked = sorted((h for r in t.res.values() for h in r), key=lambda h: -h.score)[:8]
        wording = list(
            dict.fromkeys(f"{h.clause['section_title']}: {self._cut(h.clause['text'], 120)}" for h in ranked)
        )
        new = llm.rephrase(t.question, wording)
        if not new or rules.norm(new) == rules.norm(t.question):
            return None, {}
        same_type = (rules.qtype(rules.norm(new)) or [None])[0] == (t.q4 or [None])[0]
        clean = (
            not (verify.numbers(new) - verify.numbers(t.question))
            and not (verify.abbrs(new) - verify.abbrs(t.question))
            and set(self._units_in(rules.norm(new))) <= set(self._units_in(rules.norm(t.question)))
        )
        if not (same_type and clean):
            t.tr.append(f"Переформулировка модели «{new}» меняет вопрос (тип, числа или сокращения) → не использую")
            return None, {}
        _, _, _, _, good = self._retrieve(new, t.allowed)
        pool = {u: gl for u, gl in good.items() if gl and (not unit or u == unit)}
        t.tr.append(
            f"Модель переформулировала вопрос словами регламентов: «{new}» → "
            + ("пункт найден, показываю как ближайший" if len(pool) == 1 else "однозначного пункта нет")
        )
        t.flags.append("rephrased")
        return new, pool

    def _confirm_reply(self, t, pend):
        """Ответ сотрудника на «это отвечает на ваш вопрос?»."""
        st, tr, low = t.st, t.tr, t.low
        m = rules.RE_DIGIT.fullmatch(low)
        if m:
            pick = {1: YES, 2: QA}.get(int(m.group(1)))
        elif low.strip() == rules.YES_OPTION.lower() or rules.RE_YES.match(low):
            pick = YES
        elif (
            low.strip() == rules.NO_OPTION.lower()
            or rules.RE_NO.match(low)
            or (rules.RE_QA.search(low) and len(low.split()) <= 7)
            or (rules.RE_DONTKNOW.search(low) and len(low.split()) <= 4)  # «не знаю»: решит служба качества
        ):
            pick = QA
        else:
            return None  # это новый вопрос
        # Подразделение ближайшего пункта сотрудник не выбирал: ни «да», ни «нет» не делают его подразделением
        # диалога, иначе следующий вопрос получил бы правило этого подразделения без уточнения.
        if pend.get("named", True):
            st["unit"], st["unit_named"] = pend["unit"], True
        c = self.ix.by_id.get(pend["clause"])
        if pick == QA or c is None:
            tr.append("Сотрудник: ближайший пункт не отвечает на вопрос → служба качества")
            return self._escalate(t, pend["reason"], [pend["clause"]], asked=True, question=pend["question"])
        tr.append(
            f"Сотрудник подтвердил: {c['ref']} отвечает на вопрос → отвечаю по нему; формулировка — службе качества"
        )
        # Формулировка сотрудника уходит в аналитику как кандидат в словарь; в поиск сама не попадает:
        # иначе ошибка одного сотрудника стала бы ошибкой агента.
        self.db.q(
            "insert into hints(ts, question, clause, unit, user) values(?,?,?,?,?)",
            time.time(),
            pend["question"],
            c["id"],
            pend["unit"],
            t.user,
        )
        t.question = pend["question"]
        t.q4, t.content, t.soft, _, _ = self._retrieve(pend.get("asked") or pend["question"], t.allowed)
        base = self._extract(t, [c], None)
        t.flags.append("confirmed")
        r = self._assemble(t, pend["unit"], [c], 1.0, base, None, " Пункт подтверждён вами как ответ на вопрос.")
        r.update(mode="confirmed", coverage=pend.get("cov", 0))
        return r

    # --- уточнения
    def _pick(self, pend, low):
        units, extra = pend.get("units", []), pend.get("extra", [])
        m = rules.RE_DIGIT.fullmatch(low)
        if m:
            i = int(m.group(1)) - 1
            if 0 <= i < len(units):
                return units[i]
            j = i - len(units)
            return extra[j] if 0 <= j < len(extra) else None
        if low.strip() == rules.FLAG_OPTION.lower():
            return FLAG
        if rules.RE_QA.search(low) and len(low.split()) <= 7:
            return QA
        hits = [u for u in self._units_in(low) if u in units] or self._units_in(low)
        if hits and len(low.split()) <= 7:
            return hits[0] if len(hits) == 1 else tuple(hits)
        if rules.RE_DONTKNOW.search(low):
            return QA if pend["type"] == "compare" else ALL
        return None

    def _clarify(self, st, user, question, units, turns, tr, lead=None):
        mine = self._profile(user).get("unit")
        units = sorted(units, key=lambda u: u != mine)  # подразделение сотрудника из справочника — первым
        opts = [self.name(u) + (" (ваше подразделение)" if u == mine else "") for u in units]
        extra = [ALL, QA]
        if len(units) > 1:  # заказчик: проект часто касается двух дирекций — тогда правила нужны раздельно
            opts.append("Проект комплексный — показать правила всех подразделений")
            extra = [ALL] + extra
        opts += ["Не знаю — показать все варианты", rules.QA_OPTION]
        st["pending"] = {
            "type": "clarify",
            "question": question,
            "units": list(units),
            "extra": extra,
            "turns": turns,
        }
        lead = lead or "Ответ зависит от подразделения: в их регламентах правила разные."
        text = f"{lead} О каком подразделении речь?\n" + "\n".join(f"{i}. {o}" for i, o in enumerate(opts, 1))
        return {"decision": "clarify", "text": text, "options": opts, "question": question}

    # --- случаи «Если …» внутри регламента (пример слайда: сбой доставки или ошибка шлюза)
    @staticmethod
    def _ctok(text):
        return {"не" if w in rules.NEGW else stem(w) for w in words(text) if w in rules.NEGW or w not in STOP}

    def _exclusive(self, a, b):
        """Два условия почти совпадают, но одно — отрицание другого: «данных достаточно» / «недостаточно»."""
        sa, sb = self._ctok(a), self._ctok(b)
        d = sa ^ sb
        return bool(sa & sb) and 0 < len(d) <= 6 and any(x == "не" or x.startswith(("недост", "отсутс")) for x in d)

    def _branches(self, c, question):
        def whole(cl):
            m = cl and rules.RE_IF.match(cl["text"])
            return (m.group(1).strip(), cl["text"], cl) if m else None

        cand, first = [], whole(c)
        if first:
            cand.append(first)
            if "/" not in c["no"] and "." in c["no"]:
                head, last = c["no"].rsplit(".", 1)
                for d in (-1, 1):
                    b = whole(self.ix.by_id.get(f"{c['doc']}#{head}.{int(last) + d}"))
                    if b:
                        cand.append(b)
        hl = set(self.ix.sentences(question, c))
        parts = split_parts(c["text"])
        for p in parts[1:] if first else parts:
            m = rules.RE_IF.match(p)
            if m and p in hl:  # развилка должна относиться к той части пункта, о которой спрашивают
                cand.append((m.group(1).strip(), p, c))
        for i in range(len(cand)):
            for j in range(i + 1, len(cand)):
                if self._exclusive(cand[i][0], cand[j][0]):
                    return [cand[i], cand[j]]
        return []

    def _choose(self, question, br):
        q, a, b = self._ctok(question), self._ctok(br[0][0]), self._ctok(br[1][0])
        s0, s1 = len((a - b) & q), len((b - a) & q)
        k = 0 if s0 > s1 else 1 if s1 > s0 else None
        # одно «не» случай не выбирает: «если заказчик не принял решение о покупке» — не «если изменений нет»
        return k if k is not None and ((a, b)[k] - {"не"}) & q else None

    def _case_cits(self, br, question=None):
        seen, out = set(), []
        for b in br:
            if b[2]["id"] not in seen:
                seen.add(b[2]["id"])
                out.append(self._cit(b[2], question))
        return out

    def _ask_case(self, st, question, unit, br, shown=False):
        st["pending"] = {
            "type": "case",
            "question": question,
            "unit": unit,
            "named": st.get("unit") == unit,
            "shown": shown,
            "branches": [[b[0], b[1], b[2]["id"]] for b in br],
        }
        if shown:
            opts = [self._cap(b[0]) for b in br] + ["Ничего не подходит — спросить службу качества"]
            text = "Ответ зависит от случая — привожу оба:\n\n" + "\n\n".join(
                f"{i}. Если {b[0]} — {b[2]['doc_title']}, {b[2]['ref']}:\n«{self._cut(b[1], 500)}»"
                for i, b in enumerate(br, 1)
            )
            return {
                "decision": "compare",
                "text": text + "\n\nВыберите случай или спросите службу качества.",
                "options": opts,
                "question": question,
                "citations": self._case_cits(br, question),
            }
        opts = [self._cap(b[0]) for b in br] + ["Не знаю — показать оба случая", rules.QA_OPTION]
        text = (
            f"В регламенте («{br[0][2]['doc_title']}», {br[0][2]['ref']}) для этого два разных порядка действий. "
            "Какой случай ваш?\n" + "\n".join(f"{i}. {o}" for i, o in enumerate(opts, 1))
        )
        return {
            "decision": "clarify",
            "text": text,
            "options": opts,
            "question": question,
            "citations": self._case_cits(br),
        }

    def _case_answer(self, st, question, unit, br, k):
        cond, text, c = br[k]
        st["pending"] = {"type": "answer", "question": question, "units": [], "extra": [QA, FLAG], "cites": [c["id"]]}
        cit = self._cit(c)
        cit["highlight"] = [p.strip() for p in RE_SENT.split(text) if p.strip()]
        return {
            "decision": "answer",
            "mode": "case",
            "question": question,
            "citations": [cit],
            "coverage": 1.0,
            "options": [rules.QA_OPTION, rules.FLAG_OPTION],
            "text": f"Подразделение: {self.name(unit)}.\n\nВаш случай — «{cond}». {c['doc_title']}, {c['ref']}:\n"
            f"«{self._cut(text, 900)}»",
        }

    def _case_reply(self, t, pend):
        st, tr, low = t.st, t.tr, t.low
        br = [(b[0], b[1], self.ix.by_id[b[2]]) for b in pend["branches"]]
        m = rules.RE_DIGIT.fullmatch(low)
        if m:
            pick = ({1: 0, 2: 1, 3: QA} if pend.get("shown") else {1: 0, 2: 1, 3: ALL, 4: QA}).get(int(m.group(1)))
        elif rules.RE_QA.search(low) and len(low.split()) <= 7:
            pick = QA
        elif rules.RE_DONTKNOW.search(low):
            pick = QA if pend.get("shown") else ALL
        else:
            pick = self._choose(low, br)
        if pick is None:
            return None  # это новый вопрос
        if pend.get("named", True):
            st["unit"] = pend["unit"]
        if pick == QA:
            tr.append("Случай сопоставить не удалось → однозначного ответа нет, служба качества")
            return self._escalate(
                t,
                "не удалось определить случай из регламента",
                [b[2]["id"] for b in br],
                asked=True,
                question=pend["question"],
            )
        if pick == ALL:
            tr.append("Сотрудник не знает свой случай → показываю оба с источниками")
            return self._ask_case(st, pend["question"], pend["unit"], br, shown=True)
        tr.append(f"Сотрудник выбрал случай: «{br[pick][0]}»")
        return self._case_answer(st, pend["question"], pend["unit"], br, pick)

    # --- письмо в службу качества
    def _escalate(self, t, reason, found, kind="gap", answer=None, lead=None, asked=False, question=None):
        """Передать вопрос человеку: письмо в службу качества, сотрудник в копии. Последний шаг конвейера.

        До письма: нет ли уже разъяснения на похожий вопрос; не ждёт ли такой же вопрос ответа (тогда сотрудник
        присоединяется к обращению); не исчерпан ли лимит писем с одного адреса.
        """
        st, sid, user, tr = t.st, t.sid, t.user, t.tr
        question = question or t.question
        # В обращение идёт подразделение, названное в вопросе или выбранное в уточнении. Подразделение «из диалога»
        # к новому вопросу может не относиться: иначе ответ службы качества сузится до случайного подразделения.
        unit = st.get("unit") if kind == "flag" or st.get("unit_named") else None
        # регламенты ответа не дали — возможно, его уже дала служба качества
        if kind == "gap" and not lead and not asked:
            note = self._note(st, question, unit, tr, strong=False, allowed=t.allowed)
            if note:
                return note
        with loop.GATE:  # два сотрудника с одним вопросом одновременно — одно обращение, а не два письма
            same = loop.find_open(self.db, question, unit) if kind == "gap" and not lead else None
            who_key = user if user and "@" in user else sid
            if os.environ.get("SVOD_STAND"):  # на общем стенде под одним демо-сотрудником спрашивают разные люди
                who_key = sid
            sent = self.db.one(
                "select count(*) n from tickets where ts>? and kind in ('gap','flag') and (user=? or session=?)",
                time.time() - 3600,
                "" if os.environ.get("SVOD_STAND") else who_key,
                who_key,
            )["n"]
            # общий предел стенда: новая сессия браузера — не повод для нового письма без конца
            if not same and os.environ.get("SVOD_STAND"):
                total = self.db.one(
                    "select count(*) n from tickets where ts>? and kind in ('gap','flag')", time.time() - 3600
                )["n"]
                if total >= self.cfg.get("max_tickets_per_hour_stand", 200):
                    tr.append(f"За час со стенда ушло писем в службу качества: {total} → новое не отправляю, даю адрес")
                    return {
                        "decision": "escalated",
                        "mode": "limit",
                        "question": question,
                        "text": "Ответа в регламентах нет. Служба качества за последний час получила со стенда много "
                        f"обращений, поэтому новое письмо я не отправил. Напишите им напрямую: {self.cfg['quality_email']} — "
                        "или повторите вопрос позже.",
                    }
            # не даём одному адресу завалить службу качества
            if not same and sent >= self.cfg.get("max_tickets_per_hour", 5):
                tr.append(
                    f"За час от сотрудника уже ушло писем в службу качества: {sent} → новое не отправляю, даю адрес"
                )
                return {
                    "decision": "escalated",
                    "mode": "limit",
                    "question": question,
                    "text": f"Ответа в регламентах нет. За последний час вы уже передали в службу качества {sent} вопросов — чтобы не "
                    f"перегружать коллег, новое письмо я не отправил. Напишите им напрямую: {self.cfg['quality_email']} — "
                    "или повторите вопрос позже.",
                }
            if same:
                n = loop.add_asker(self.db, same["id"], sid, user)
                tr.append(
                    f"Такой вопрос уже ждёт ответа службы качества ({same['id']}) → новое письмо не отправляю, "
                    f"добавляю вас к обращению (спросивших: {n})"
                )
                return {
                    "decision": "escalated",
                    "ticket": same["id"],
                    "question": question,
                    "text": f"Ответа в регламентах нет. Такой вопрос уже передан в службу качества — обращение {same['id']}. "
                    "Ответ придёт и вам: я пришлю его сюда, как только служба качества ответит.",
                }
            # на открытом стенде адрес задаёт клиент: копию ставим только на адрес из справочника сотрудников
            copy = not (os.environ.get("SVOD_STAND") and user and "@" in user and user.lower() not in self.directory)
            if not copy:
                tr.append("Адреса нет в справочнике сотрудников → письмо без копии на него")
            prof = self._profile(user)
            who = f"{prof['name']} ({user})" if prof.get("name") else user
            tid = (
                "без письма: контрольный прогон"
                if self.dry
                else loop.ticket(
                    self.db,
                    self.cfg,
                    self.ix,
                    kind,
                    sid,
                    user,
                    question,
                    unit,
                    reason,
                    found,
                    answer=answer,
                    who=who,
                    copy=copy,
                )
            )
        tr.append(f"Письмо в службу качества ({self.cfg['quality_email']}), сотрудник в копии: обращение {tid}")
        near = [self.ix.by_id[i] for i in found[:2] if i in self.ix.by_id]
        copy = "вы в копии письма" if copy and user and "@" in user else "ответ придёт сюда, в этот чат"
        mail = f"Вопрос передан в службу качества ({self.cfg['quality_email']}), {copy}. Обращение {tid}."
        if lead:
            text = f"{lead}\n\n{mail}"
        elif kind == "flag":
            text = (
                f"Спасибо, что сообщили. Ответ и источники переданы в службу качества ({self.cfg['quality_email']}), "
                f"{copy}. Если ответ исправят, я сохраню разъяснение и буду отвечать по нему. Обращение {tid}."
            )
        else:
            hint = (
                (
                    "\n\nБлижайшие по теме пункты (это не ответ): "
                    + "; ".join(f"{c['doc_title']}, {c['ref']}" for c in near)
                )
                if near
                else ""
            )
            why = "" if reason == "в регламентах нет ответа" else f" ({reason})"
            # Уточнение не удалось: ответ в регламентах есть, но зависит от подразделения или случая. Как на слайде
            # задачи: «прямо сообщает, что однозначный ответ дать не может, и предлагает обратиться в службу качества».
            head = (
                "Однозначный ответ дать не могу: правило зависит от подразделения или случая, а выбрать его не удалось"
                if reason in ("не удалось уточнить подразделение", "ни один вариант не подошёл")
                else f"Ответа в регламентах нет{why}"
            )
            text = (
                f"{head}. Из общих знаний не отвечаю, чтобы не ввести вас в заблуждение. "
                f"{mail} Ответ я сохраню и буду использовать для похожих вопросов.{hint}"
            )
        return {
            "decision": "escalated",
            "ticket": tid,
            "question": question,
            "citations": [self._cit(c) for c in near],
            "text": text,
        }
