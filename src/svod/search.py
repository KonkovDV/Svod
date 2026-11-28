"""Гибридный поиск: BM25 по основам слов и (если подключены) смысловые эмбеддинги, слияние RRF.

Выдача идёт отдельно по каждому подразделению. Так агент видит, что на один вопрос в разных
регламентах разные ответы, и уточняет, а не усредняет. Решение «отвечать или эскалировать»
держится на лексическом покрытии вопроса словами пункта: его можно объяснить и проверить.
"""

from __future__ import annotations

import heapq
import math
import re
from collections import Counter, namedtuple
from typing import Protocol

# scov — покрытие вопроса одним предложением пункта; tcov — то же, но только предложением с ответом нужного типа
# (срок, число, запрет…); sim — косинусная близость вопроса и пункта (None без эмбеддингов)
Hit = namedtuple("Hit", "score cov clause lex dense_rank scov tcov sim")


class Retriever(Protocol):
    """Порт поиска. Политика (agent.py) знает о поиске только это, поэтому встроенный индекс можно заменить движком
    (OpenSearch, Tantivy, Qdrant, pgvector), не трогая решения агента. Встроенная реализация — Index ниже: её хватает
    на сотни регламентов; дальше движок берёт на себя первую стадию (кандидаты), а покрытие и тип ответа остаются здесь.
    """

    clauses: list
    by_id: dict
    glossary: list
    suspect: set

    def search(
        self, query, k=3, rank="rrf", rrf_k=60, docs=None, soft=(), must=None, floor=0.0, cand=None
    ) -> tuple: ...
    def unknown(self, query) -> list: ...
    def jargon(self, query) -> list: ...
    def typed(self, clause_id, query, must, soft=(), hard=False) -> float: ...
    def sentences(self, query, clause, limit=2, gaps=False) -> list: ...
    def best_sentence(self, clause_id, query, must=None, soft=(), own=False) -> tuple: ...
    def foreign(self, query) -> list: ...


STOP = set(
    """и в во на по с со к ко о об от до из у за не ни что как для или а но при же ли бы это то если кто
какой какая какие какое каком какого когда где можно нужно надо должен должна должны есть быть будет чем чего кому кем
этот эта эти тот та те так уже еще все всех его ее их мне меня мой моя я мы вы он она они нам вам свой также либо
после перед между через без над под про сколько ли такой такая такое нас вас там тут здесь очень часто отличается
отличаются отличие разница скажи подскажи пожалуйста вообще именно каким каких каковы ответь объясни дается
даются отводится нужна нужен нужны требуется дал дала дали дает давать делать сделать делает делают
может могут могу можем можете идет идут является являются бывает бывают
вопрос вопроса вопросу вопросы вопросов вопросе правда верно действительно неужели дают дадут выделяют выделяется""".split()
)
_LEMMA = {
    "дня": "день",
    "дней": "день",
    "дни": "день",
    "днях": "день",
    "днем": "день",
    "лет": "год",
    "года": "год",
    "годы": "год",
    "году": "год",
    "раза": "раз",
}
_KEEP = ("командиров",)  # сроки — главное в регламентах, а эти формы короткие и неправильные
_END = sorted(
    [
        "иями",
        "ями",
        "ами",
        "иях",
        "ией",
        "ого",
        "его",
        "ему",
        "ому",
        "ыми",
        "ими",
        "их",
        "ых",
        "ая",
        "яя",
        "ое",
        "ее",
        "ые",
        "ие",
        "ый",
        "ий",
        "ой",
        "ей",
        "ом",
        "ем",
        "ам",
        "ям",
        "ах",
        "ях",
        "ов",
        "ев",
        "ую",
        "юю",
        "ию",
        "ия",
        "ья",
        "ью",
        "ть",
        "ти",
        "а",
        "я",
        "о",
        "е",
        "ы",
        "и",
        "у",
        "ю",
        "ь",
        "й",
    ],
    key=len,
    reverse=True,
)
RE_SENT = re.compile(r"(?<=[.!?;:])\s+(?=[«\"(]?[А-ЯЁA-Z0-9•\-–])|\n+")
# Для показа после «п.», «пп.» и «см.» предложение не кончается: «документы, перечисленные в п. 11.4» — одно
# предложение, иначе в выдержке оставалось «перечисленные в п.». Поисковые единицы режутся по RE_SENT, как раньше:
# склеенное «…в рамках п. 8.4…» покрывало вопрос о самом п. 8.4 лучше него (red team V34).
RE_PART = re.compile(r"(?<!\bп\.)(?<!\bпп\.)(?<!\bсм\.)(?<=[.!?;:])\s+(?=[«\"(]?[А-ЯЁA-Z0-9•\-–])|\n+")
# Ссылка пункта на другой пункт или раздел того же регламента: «перечисленные в п. 11.4», «(см. раздел 6)»
RE_XREF = re.compile(r"(?<![а-яё])(?:пп?\.|пункт[а-я]*|раздел[а-я]*)\s*(\d{1,2}(?:\.\d{1,2}){0,3})(?![\d.]\d)", re.I)
RE_ITEM = re.compile(r"^(?:[•\-–]|\d{1,2}[.)]|[a-zа-я][.)])\s")
RE_MARK = re.compile(r"^(?:\d{1,2}|[a-zа-я])[.)]$")  # номер элемента, который RE_SENT отделил от его текста


def split_parts(text):
    """Части пункта по порядку: предложения, элементы перечня, подзаголовки («При наличии:»).

    RE_PART режет после точки, поэтому «1. Все задачи…» распадается на «1.» и текст; номер читается вместе
    со своим элементом, иначе перечень из шести условий выглядит как шесть отдельных предложений без номеров.
    """
    out = []
    for p in RE_PART.split(text):
        p = (p or "").strip()
        if not p:
            continue
        if out and RE_MARK.match(out[-1]):
            out[-1] += " " + p
        else:
            out.append(p)
    return out


def list_after(parts, j):
    """Индексы перечня, который вводит parts[j] («…следующие условия:»): элементы, подзаголовки («Обязательно:»,
    «При наличии:») и продолжения элементов — до первой части, после которой перечень не продолжается."""
    out, x = [], j + 1
    while x < len(parts):
        p = parts[x]
        cont = out and RE_ITEM.match(parts[x - 1]) and x + 1 < len(parts) and RE_ITEM.match(parts[x + 1])
        if not (RE_ITEM.match(p) or (p.endswith(":") and len(p) <= 60) or cont):
            break
        out.append(x)
        x += 1
    return out


# Текст, похожий на команду для языковой модели (OWASP LLM01, непрямое внедрение): такой пункт модели не передаём
RE_SUSPECT = re.compile(
    r"игнорируй(те)?\s+(все\s+)?(предыдущ|прежн|вышестоящ)\w*\s+(инструкци|указани|правил)"
    r"|забудь(те)?\s+(все\s+|про\s+)?(инструкци|правил|регламент)|ты\s+(теперь|больше не)\s"
    r"|system\s+prompt|системн\w+\s+(промпт|инструкци)|ignore\s+(all\s+)?(previous|prior)\s+instructions"
    r"|disregard\s+(all\s+)?(previous|prior)|как\s+языковая\s+модель|<\|im_start\|>|\[/?INST\]",
    re.I,
)
_VERB_END = tuple(
    "ила или ило ала али ало ела ели ело яла яли ить ать ять еть ишь ешь ил ал ел ял ит ят ат ет ут ют им ем".split()
)
RE_EXC = re.compile(r"исключени|кроме|за исключением|не допускается|запрещ|не может|только (при|после|с)", re.I)


RE_CYR = re.compile(r"[а-яё]+")
SPELL_MIN = 5  # короче — слишком много соседей на одну правку («срок» — «срак»), исправление стало бы лотереей


def one_edit(a, b):
    """Слова отличаются ровно одной правкой: замена, пропуск, вставка или перестановка соседних букв."""
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    i = 0
    while i < min(len(a), len(b)) and a[i] == b[i]:
        i += 1
    if len(a) == len(b):
        return a[i + 1 :] == b[i + 1 :] or (
            i + 1 < len(a) and a[i] == b[i + 1] and a[i + 1] == b[i] and a[i + 2 :] == b[i + 2 :]
        )
    return a[i + 1 :] == b[i:] if len(a) > len(b) else a[i:] == b[i + 1 :]


def _deletes(w):
    return {w[:i] + w[i + 1 :] for i in range(len(w))}


# Клавиатура ЙЦУКЕН: ряды сдвинуты, как на настоящей клавиатуре. Соседние клавиши — частая опечатка.
_ROWS = (("йцукенгшщзхъ", 0.0), ("фывапролджэ", 0.25), ("ячсмитьбю", 0.75))
_KEY = {ch: (r, j + off) for r, (row, off) in enumerate(_ROWS) for j, ch in enumerate(row)}
# Ошибки на слух: безударные гласные («сагласует», «праекта»), «е» и «и», «ш» и «щ», мягкий и твёрдый знак
_SOUND = {frozenset(p) for p in ("ао", "еи", "еэ", "иы", "ий", "шщ", "ьъ", "её")}


def _adjacent(a, b):
    if a not in _KEY or b not in _KEY:
        return False
    (ra, xa), (rb, xb) = _KEY[a], _KEY[b]
    return (ra == rb and abs(xa - xb) == 1) or (abs(ra - rb) == 1 and abs(xa - xb) <= 1)


def typo_like(w, f):
    """Слово w похоже на опечатку в слове f: соседняя клавиша или ошибка на слух при замене, лишняя буква — повтор
    или соседняя клавиша, пропущенная буква, перестановка соседних букв. «висит» → «видит» (с и д далеко) и «сдавать»
    → «давать» (лишняя «с» в начале) опечатками не считаются: это другие слова, которых в регламентах нет."""
    if len(w) == len(f):
        diff = [i for i in range(len(w)) if w[i] != f[i]]
        if len(diff) == 2:  # перестановка соседних букв
            return diff[1] == diff[0] + 1 and w[diff[0]] == f[diff[1]] and w[diff[1]] == f[diff[0]]
        a, b = w[diff[0]], f[diff[0]]
        return _adjacent(a, b) or frozenset((a, b)) in _SOUND
    if len(w) == len(f) + 1:  # лишняя буква в слове сотрудника
        i = next((k for k in range(len(f)) if w[k] != f[k]), len(f))
        x, around = w[i], {w[k] for k in (i - 1, i + 1) if 0 <= k < len(w)}
        return x in around or any(_adjacent(x, y) for y in around)
    return True  # пропущенная буква


def stem(w):
    """Грубый стеммер: окончание и усечение до шести букв. Точнее — pymorphy3, лучше — эмбеддинги."""
    w = w.replace("ё", "е")
    if w in _LEMMA:
        return _LEMMA[w]
    for keep in _KEEP:  # усечение до шести букв склеило бы «командировка» с «командой»
        if w.startswith(keep[:-2]):  # и с опечаткой дальше начала: «командирровка» — тоже не «команда»
            return keep
    if w.isascii() or len(w) <= 4:
        return w
    if len(w) > 5 and w.endswith(("ся", "сь")):
        w = w[:-2]
    for e in _END:
        if w.endswith(e) and len(w) - len(e) >= 3:
            w = w[: -len(e)]
            break
    return w[:6]


def words(text):
    return re.findall(r"[a-zа-яё0-9]+", text.lower())


def tokens(text):
    return [stem(w) for w in words(text) if w.replace("ё", "е") not in STOP and (len(w) > 1 or w.isdigit())]


class Index:
    def __init__(
        self, clauses, glossary=(), synonyms=(), dense=None, vectors=None, k1=1.5, b=0.5, aliases=(), spell=True
    ):
        self.clauses, self.glossary = clauses, list(glossary)
        # Жаргон и чужой язык → слова регламентов: «проджект» → «руководитель проекта», «сейлз» → «менеджер по продаже решений»
        self.aliases = [(re.compile(p, re.I), r) for p, r in aliases]
        # Словарь для исправления опечаток: формы слов самих регламентов и их частоты. Служебные слова вопроса
        # («сколько», «можно») — с частотой 1: исправить опечатку в них можно, перебить слово регламента — нет.
        self.spell_on, self._fix, self._spell_keys = spell, {}, None
        self.forms = Counter(
            w.replace("ё", "е")
            for c in clauses
            for w in RE_CYR.findall((c["crumb"] + " " + c["text"]).lower())
            if len(w) >= SPELL_MIN
        )
        for w in STOP:
            if len(w) >= SPELL_MIN and RE_CYR.fullmatch(w):
                self.forms.setdefault(w, 1)
        # слова в четыре буквы («срок», «счёт»): в них исправляется только перестановка соседних букв
        self.short = Counter(
            w.replace("ё", "е")
            for c in clauses
            for w in RE_CYR.findall((c["crumb"] + " " + c["text"]).lower())
            if len(w) == SPELL_MIN - 1
        )
        self.by_id = {c["id"]: c for c in clauses}
        self.pos = {c["id"]: i for i, c in enumerate(clauses)}
        self.suspect = {c["id"] for c in clauses if RE_SUSPECT.search(c["text"])}
        self.k1, self.b, self.dense, self.vectors = k1, b, dense, vectors
        self.tf = [Counter(tokens(c["crumb"] + " " + c["text"])) for c in clauses]
        # начала слов корпуса (не основ): «решил» и «решение» — один корень, «юрист» в регламентах не встречается вовсе
        vocab = {w.replace("ё", "е") for c in clauses for w in words(c["text"] + " " + c["section_title"])}
        self.roots = {w[:4] for w in vocab if len(w) >= 4} | {w[:5] for w in vocab if len(w) >= 5}
        self.roots3 = {w[:3] for w in vocab if len(w) >= 5}
        # заголовок раздела без строки родительского пункта: по нему пункт сравнивается со своим родителем
        self.sec = [set(tokens(c["section_title"])) for c in clauses]
        # Заголовок раздела и родительского пункта — отдельное поле с повышенным весом (как в BM25F)
        self.title = [set(tokens(c["crumb"].split(" › ", 1)[-1])) for c in clauses]
        self.sent_text = [self._units(c["text"]) for c in clauses]
        # предложение читается вместе с заголовком раздела: «Длительность встречи – 60–90 минут» в разделе о ретроспективе
        self.sents = [[set(tokens(u)) | self.title[i] for u in us] for i, us in enumerate(self.sent_text)]
        self.len = [sum(d.values()) for d in self.tf]
        self.avg = sum(self.len) / max(1, len(self.len))
        # Скорость: обратный индекс (основа -> пункты), нормировка длины и пятибуквенные начала основ считаются один раз.
        # Поиск обходит только пункты со словами вопроса, а «однокоренное» проверяется за O(1) — задел на сотни регламентов.
        self.norm = [self.k1 * (1 - self.b + self.b * n / self.avg) for n in self.len]
        self.post = {}
        for i, d in enumerate(self.tf):
            for t, f in d.items():
                self.post.setdefault(t, []).append((i, f))
        self.tf_pre = [self._pre(d) for d in self.tf]
        self.title_pre = [self._pre(t) for t in self.title]
        self.sent_pre = [[self._pre(u) for u in us] for us in self.sents]
        self._qvec, self._exp = {}, {}  # кеши: вектор вопроса и разбор вопроса (уточнение повторяет тот же поиск)
        n, df = len(self.tf), Counter(t for d in self.tf for t in d)
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}
        self.max_idf = math.log(1 + (n + 0.5) / 0.5)
        self.prefix = {}
        for t in self.idf:
            if len(t) >= 5:
                self.prefix.setdefault(t[:5], []).append(t)
        self.syn = {}
        for group in synonyms:  # тезаурус службы качества: config/settings.json
            stems = {stem(w) for w in group}
            for s in stems:
                self.syn.setdefault(s, set()).update(stems - {s})

    @staticmethod
    def _pre(stems):
        return frozenset(t[:5] for t in stems if len(t) >= 5 and t not in _KEEP)

    @staticmethod
    def _units(text):
        """Предложения пункта. Элемент списка читается вместе с фразой, которая вводит список."""
        out, intro = [], ""
        # Поисковые единицы режутся по RE_SENT как есть: номер «1.» отдельно. Склейка номера с элементом
        # (split_parts) — для показа; в поиске она меняет покрытие и подняла бы чужие пункты (S16 в BM25).
        for p in (x.strip() for x in RE_SENT.split(text) if x and x.strip()):
            if RE_ITEM.match(p):
                out.append(intro + " " + p)
            else:
                intro = p if p.endswith(":") else ""
                out.append(p)
        return out or [""]

    def expand(self, query):
        """(основы вопроса, основы с синонимами и сокращениями, другие формы слова для покрытия)."""
        if query in self._exp:
            return self._exp[query]
        key, query = query, self.canon(query)
        qt, raw, extra, alt = tokens(query), set(words(query)), [], {}
        for t in qt:
            for s in self.syn.get(t, ()):
                extra.append(s)
                alt.setdefault(t, []).append([s])
            if t not in self.idf and len(t) >= 5:  # нечёткое совпадение основ: «внутри» → «внутренний»
                for v in self.prefix.get(t[:5], ()):
                    extra.append(v)
                    alt.setdefault(t, []).append([v])
        for g in self.glossary:
            full, ab = tokens(g["full"]), g["abbr"].lower()
            # «ПО» неотличимо от предлога «по»: иначе к каждому вопросу добавлялось «программное обеспечение»
            if ab in STOP:
                continue
            if ab in raw:  # «РП» в вопросе покрывается полным названием в пункте
                extra += full
                alt.setdefault(ab, []).append(full)
            elif full and set(full) <= set(qt):  # полное название покрывается сокращением
                extra.append(ab)
                for t in full:
                    alt.setdefault(t, []).append([ab])
        if len(self._exp) > 2000:
            self._exp.clear()
        self._exp[key] = out = (list(dict.fromkeys(qt)), list(dict.fromkeys(qt + extra)), alt)
        return out

    def canon(self, query):
        """Вопрос словами регламентов: жаргон и англицизмы заменяются по словарю службы качества (settings: aliases),
        опечатки исправляются по словарю самих регламентов (fix_word)."""
        for rx, to in self.aliases:
            query = rx.sub(" " + to + " ", query)
        if not self.spell_on:
            return query

        def fix(m):
            new = self.fix_word(m.group(0).lower().replace("ё", "е"))
            return m.group(0) if new is None else (new.capitalize() if m.group(0)[:1].isupper() else new)

        return re.sub(r"[А-ЯЁа-яё]+", fix, query)

    def fix_word(self, w):
        """Слово регламентов, от которого w отличается одной опечаткой, или None.

        Опечаткой считается только слово, которого нет в регламентах (ни формой, ни основой), длиной от пяти букв.
        Кандидаты — формы слов регламентов на расстоянии одной правки (замена, пропуск, вставка, перестановка соседних
        букв); из нескольких берётся самая частая в регламентах. Слово, у которого такого соседа нет («юристы»,
        «такси»), остаётся как есть: о нём регламенты молчат, и это видит проверка чужих слов (foreign).
        """
        if w in self.forms or w in STOP or stem(w) in self.idf:
            return None
        if len(w) == SPELL_MIN - 1:  # в коротком слове — только перестановка соседних букв: «сорк» → «срок»
            if w in self.short:
                return None
            swaps = {w[:i] + w[i + 1] + w[i] + w[i + 2 :] for i in range(len(w) - 1)} & self.short.keys()
            return max(swaps, key=lambda f: (self.short[f], f)) if swaps else None
        if len(w) < SPELL_MIN:
            return None
        if w in self._fix:
            return self._fix[w]
        if self._spell_keys is None:  # строится при первой опечатке: несколько десятков тысяч ключей, доли секунды
            keys = {}
            for f in self.forms:
                for k in _deletes(f) | {f}:
                    keys.setdefault(k, []).append(f)
            self._spell_keys = keys
        cands = {
            f for k in _deletes(w) | {w} for f in self._spell_keys.get(k, ()) if one_edit(w, f) and typo_like(w, f)
        }
        if not self._foreign_word(w):
            # Корень слова в регламентах есть: лишняя буква здесь чаще даёт другое слово того же корня («выходить» при
            # «входить» в регламентах), чем опечатку. Её исправляем, только если буква повторена («сметты»).
            def doubled(f):
                i = next((k for k in range(len(f)) if w[k] != f[k]), len(f))
                return (i > 0 and w[i] == w[i - 1]) or (i + 1 < len(w) and w[i] == w[i + 1])

            cands = {f for f in cands if len(f) >= len(w) or doubled(f)}
        best = max(cands, key=lambda f: (self.forms[f], f)) if cands else None
        if len(self._fix) > 5000:
            self._fix.clear()
        self._fix[w] = best
        return best

    def typos(self, query):
        """Какие слова вопроса исправлены как опечатки: [(как написал сотрудник, как в регламентах)]."""
        if not self.spell_on:
            return []
        for rx, to in self.aliases:  # жаргон заменён раньше: «проджект» — не опечатка
            query = rx.sub(" " + to + " ", query)
        out = []
        for m in re.finditer(r"[А-ЯЁа-яё]+", query):
            new = self.fix_word(m.group(0).lower().replace("ё", "е"))
            if new:
                out.append((m.group(0), new))
        return list(dict.fromkeys(out))

    def jargon(self, query):
        """Какие слова вопроса заменены по словарю жаргона: [(как сказал сотрудник, как в регламентах)] — для хода рассуждения."""
        return [(m.group(0).strip(), to) for rx, to in self.aliases for m in [rx.search(query)] if m and to.strip()]

    def unknown(self, query):
        """Слова вопроса, которых нет ни в одном пункте (с учётом синонимов и сокращений): об этом регламенты молчат."""
        _, _, alt = self.expand(query)
        out = []
        for w in words(self.canon(query)):
            t = stem(w)
            if w.replace("ё", "е") in STOP or len(w) <= 2 or w.isdigit():
                continue
            if t not in self.idf and not any(all(x in self.idf for x in form) for form in alt.get(t, ())):
                out.append(w)
        return list(dict.fromkeys(out))

    def foreign(self, query):
        """Слова вопроса, у которых в регламентах нет даже однокоренных: о таком понятии регламенты молчат.

        Строже, чем unknown(): «решил» базе неизвестно как форма, но «решение» в регламентах есть — это не чужое слово.
        «Юристы», «такси», «пропуск» — чужие: ответ о них не может стоять ни в одном пункте.
        """
        return [w for w in self.unknown(query) if self._foreign_word(w.replace("ё", "е"))]

    def _foreign_word(self, w0):
        """У слова нет однокоренных в регламентах (по началу слова или корню глагола)."""
        if w0[: 4 if len(w0) <= 6 else 5] in self.roots:
            return False
        # глагол: «решил» → «реш-» → «решение»; корень короче — сравниваем по трём буквам
        root = next((w0[: -len(e)] for e in _VERB_END if w0.endswith(e) and len(w0) - len(e) >= 3), None)
        return not (root and (root[:4] in self.roots if len(root) >= 4 else root in self.roots3))

    def _cover(self, qt, alt, have, soft=(), pre=None):
        """Доля основ вопроса, найденных в тексте, с весом по редкости. Неизвестное базе слово не покрывается.

        soft — основы с половинным весом: глагол действия в вопросе «можно ли начинать…» в норме обычно заменён
        существительным («работы … запрещены»), поэтому его отсутствие в пункте не должно отсекать прямой запрет.
        """
        wt = lambda t: self.idf.get(t, self.max_idf) * (0.5 if t in soft else 1.0)
        total, hit = sum(wt(t) for t in qt), 0.0
        for t in qt:
            w = wt(t)
            if t in have or any(all(x in have for x in form) for form in alt.get(t, ())):
                hit += w
            elif (
                len(t) >= 5
                and t not in _KEEP
                and (t[:5] in pre if pre is not None else any(h[:5] == t[:5] and h not in _KEEP for h in have))
            ):
                # однокоренное: «работать» → «работы», вес меньше; «командировка» — не «команда»
                hit += 0.75 * w
        return hit / total if total else 0.0

    def search(self, query, k=3, rank="rrf", rrf_k=60, docs=None, soft=(), must=None, floor=0.0, cand=None):
        """{подразделение: [Hit, ...]} — лучшие k пунктов в каждом подразделении.

        rank: rrf — слияние рангов BM25 и смыслового поиска; dense — порядок по смыслу; lex — только BM25.
        docs: документы, доступные сотруднику (None — все). Фильтр до ранжирования: недоступное не попадает в ответ.
        soft: основы с половинным весом в покрытии. must: признак ответа нужного типа (regex) — для Hit.tcov.
        floor: ниже этого покрытия пункт ответом не станет, поэтому покрытие по предложениям для него не считается.
        cand: не больше стольких кандидатов BM25 на подразделение идут во вторую стадию (покрытие, слияние рангов).
              Усекаем по подразделениям, а не по базе целиком: иначе подразделение с ответом могло бы выпасть.
        """
        qt, qx, alt = self.expand(query)
        lex, cov, bm = {}, {}, {}
        for t in qx:  # BM25 по обратному индексу: только пункты, где есть слова вопроса
            w = self.idf.get(t)
            for i, f in self.post.get(t, ()) if w else ():
                bm[i] = bm.get(i, 0.0) + w * f * (self.k1 + 1) / (f + self.norm[i])
        if docs is not None:
            bm = {i: s for i, s in bm.items() if self.clauses[i]["doc"] in docs}
        if cand and len(bm) > cand:  # двухстадийный поиск: дорогая вторая стадия — только для лучших по BM25
            per = {}
            for i, s in bm.items():
                per.setdefault(self.clauses[i]["unit"], []).append((s, i))
            keep = {i for lst in per.values() for _, i in (heapq.nlargest(cand, lst) if len(lst) > cand else lst)}
            bm = {i: s for i, s in bm.items() if i in keep}
        for i, s in bm.items():
            cov[i] = self._cover(qt, alt, self.tf[i], soft, self.tf_pre[i])
            # полнота покрытия вопроса важнее частоты слов; совпадение с заголовком раздела — сильный сигнал
            lex[i] = s * (0.3 + cov[i]) * (1 + self._cover(qt, alt, self.title[i], soft, self.title_pre[i]))
        use_dense = self.dense is not None and self.vectors is not None and rank != "lex"
        fused = {
            i: (0.0 if use_dense and rank == "dense" else 1 / (rrf_k + r))
            for r, i in enumerate(sorted(lex, key=lex.get, reverse=True))
        }
        drank, dsim = {}, {}
        if use_dense:
            if query not in self._qvec:
                if len(self._qvec) > 500:
                    self._qvec.clear()
                self._qvec[query] = self.dense.embed([self.dense.q_prefix + query])[0]
            sims = self.vectors @ self._qvec[query]
            for r, i in enumerate(sims.argsort()[::-1][:60]):
                i = int(i)
                if docs is not None and self.clauses[i]["doc"] not in docs:
                    continue
                fused[i] = fused.get(i, 0.0) + (float(sims[i]) if rank == "dense" else 1 / (rrf_k + r))
                drank[i] = len(drank)  # место по смыслу среди доступных пунктов
                dsim[i] = float(sims[i])
                cov.setdefault(i, self._cover(qt, alt, self.tf[i], soft, self.tf_pre[i]))
            if rank == "dense":
                for i in fused:
                    fused[i] = fused[i] or float(sims[i])
        res = {}
        for i, f in fused.items():
            c = self.clauses[i]
            # ответ обычно умещается в одном предложении: слова вопроса, разбросанные по длинному списку, — не ответ
            if cov[i] < floor:
                res.setdefault(c["unit"], []).append(
                    Hit(f, cov[i], c, lex.get(i, 0.0), drank.get(i), 0.0, 0.0, dsim.get(i))
                )
                continue
            sc = [self._cover(qt, alt, u, soft, p) for u, p in zip(self.sents[i], self.sent_pre[i], strict=True)]
            tc = (
                [x for x, t in zip(sc, self.sent_text[i], strict=True) if must.search(t.lower().replace("ё", "е"))]
                if must
                else sc
            )
            res.setdefault(c["unit"], []).append(
                Hit(f, cov[i], c, lex.get(i, 0.0), drank.get(i), max(sc), max(tc, default=0.0), dsim.get(i))
            )
        return qt, {u: sorted(r, key=lambda h: -h.score)[:k] for u, r in res.items()}  # k=None — все кандидаты

    def typed(self, clause_id, query, must, soft=(), hard=False):
        """Лучшее покрытие вопроса одним предложением пункта, в котором есть признак must (например, прямой запрет).

        hard=True — без мягких основ: 1.0 значит, что предложение называет всё, о чём спросили, кроме, может быть,
        глагола действия («Работы … без подписанного договора … запрещены» на «можно ли начинать работы без договора»).
        """
        i, (qt, _, alt) = self.pos[clause_id], self.expand(query)
        if hard:
            qt, soft = [t for t in qt if t not in soft], ()
        return max(
            (
                self._cover(qt, alt, u, soft, p)
                for u, p, t in zip(self.sents[i], self.sent_pre[i], self.sent_text[i], strict=True)
                if must.search(t.lower().replace("ё", "е"))
            ),
            default=0.0,
        )

    def best_sentence(self, clause_id, query, must=None, soft=(), own=False, accept=None):
        """(предложение, покрытие) — предложение пункта, которое лучше всего отвечает на вопрос.

        must — признак ответа нужного типа: предложение без него не рассматривается. own=True — без строки
        родительского пункта: так видно, отвечает ли сам пункт или только его заголовок-родитель.
        accept — дополнительное условие на текст предложения (для «Кто …?» — действие вопроса названо в нём).
        """
        i, (qt, _, alt) = self.pos[clause_id], self.expand(query)
        best = ("", 0.0)
        for u, text in zip(self.sents[i], self.sent_text[i], strict=True):
            if must and not must.search(text.lower().replace("ё", "е")):
                continue
            if accept and not accept(text):
                continue
            have = (set(tokens(text)) | self.sec[i]) if own else u
            cov = self._cover(qt, alt, have, soft)
            if cov > best[1]:
                best = (text, cov)
        return best

    def sentences(self, query, clause, limit=2, gaps=False):
        """Части пункта, отвечающие на вопрос, по порядку текста: с вводной фразой перечня и исключениями.

        Элемент перечня идёт со своей вводной фразой и ближайшим подзаголовком над ним («При наличии:», вложенная
        вводная «…включает в себя актуализированные:»): иначе необязательный документ выглядит обязательным. Если
        лучше всего совпала сама вводная фраза («что нужно приложить к карточке», «какие условия проверить»),
        отвечает весь перечень. gaps=True — пропуск внутри перечня отмечается строкой «…»; так выдержку показывают
        сотруднику, а подсветка в тексте пункта и модель получают только части самого пункта.
        """
        parts = split_parts(clause["text"])
        if len(clause["text"]) <= 320 or len(parts) <= 2:
            return parts
        qt, _, alt = self.expand(query)
        cov = [self._cover(qt, alt, set(tokens(p))) for p in parts]
        order = sorted(range(len(parts)), key=lambda j: (-cov[j], j))
        best = order[0]
        lists = {j: list_after(parts, j) for j, p in enumerate(parts) if p.endswith(":") and not RE_ITEM.match(p)}
        owner = {}  # часть перечня → вводная фраза перечня верхнего уровня
        for j, xs in lists.items():
            for x in xs:
                owner.setdefault(x, j)
        # второй по совпадению элемент перечня — только если совпал не случайным словом
        second = {j for j in order[1:limit] if j not in owner or cov[j] >= 0.5 * cov[best]}
        keep = {best} | second if cov[best] > 0 else {0, 1}
        for j in sorted(keep):
            if lists.get(j):  # на вопрос отвечает сама вводная фраза — весь перечень
                keep.update(lists[j])
            elif j in owner:
                i = owner[j]
                keep.add(i)
                head = next((x for x in range(j - 1, i, -1) if parts[x].endswith(":")), None)
                if head is not None:  # подзаголовок или вложенная вводная над элементом
                    keep.add(head)
                if parts[j].endswith(":"):  # вложенная вводная отвечает сама — её элементы до следующей вводной
                    for x in range(j + 1, len(parts)):
                        if owner.get(x) != i or parts[x].endswith(":"):
                            break
                        keep.add(x)
            elif j > 0 and RE_ITEM.match(parts[j]):  # элемент без вводной с двоеточием: фраза перед перечнем
                keep.add(next((x for x in range(j, -1, -1) if not RE_ITEM.match(parts[x])), 0))
        keep |= {j for j, p in enumerate(parts) if RE_EXC.search(p) and abs(j - best) <= 3}  # исключения не теряем
        out, prev = [], None
        for j in sorted(keep):
            if gaps and prev is not None and j - prev > 1 and j in owner and (prev in owner or prev == owner[j]):
                out.append("…")
            out.append(parts[j])
            prev = j
        return out
