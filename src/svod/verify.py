"""Независимая проверка текста модели. Модель предлагает — проверка решает.

Контракт. На входе утверждения модели: текст, ссылка на пункт (cite) и цитата из него (quote). Утверждение
показывается сотруднику, только если прошло все проверки ниже; иначе его место занимает дословное предложение
регламента (agent/answers.py). Проверка не знает о модели ничего и не обращается к сети: это обычные функции над
строками, поэтому результат воспроизводим, а каждая проверка покрыта тестом (tests/test_integrations.py).

Что проверяется у каждого утверждения:
  1. ссылка — только на пункт, выданный модели;                  выдуманный источник
  2. цитата почти дословно есть в этом пункте;                    пересказ «по мотивам»
  3. запрет в цитате остаётся запретом в утверждении и наоборот;  «можно», «не запрещается» вместо «запрещается»
     обязанность не снята и не стала возможностью;                 «не обязательно», «можно пропустить», «может»
  4. утверждение опирается на слова своей цитаты;                 текст, не связанный с цитатой
  5. числа, роли и термины — только из пункта;                    «5 дней» вместо «3 рабочих дней», «РП» вместо «SS»
     (из вопроса берутся только коды подразделений: посылка сотрудника ответ не подтверждает)
     роль — из самой цитаты, а не из соседнего предложения;       «отвечает руководитель проекта» вместо «Логист»
     единица срока та же;                                          «3 календарных дня» вместо «3 рабочих дней»
  6. пункт относится к выбранному подразделению;                  смешение регламентов
  7. усилители («всегда», «только», «обязательно») есть в пункте;  ужесточение правила
  7а. граница числа из цитаты сохранена («не менее чем за 3 дня»);   «за 3 дня» вместо «не менее чем за 3 дня»
  7б. у срока то же направление и то же событие;                  «после» вместо «до», «до старта работ» вместо
                                                                  «до подачи конкурса» при том же числе
  7в. точный срок не размыт;                                      «примерно 3 дня» при «3 рабочих дня»
  7г. составное условие не потеряло часть;                        «без договора» вместо «без договора и сметы»
  7д. «и» не стало «или», оговорка цитаты не пропала;             «если иное не согласовано» исчезло из пересказа
  3а. обязанность не стала советом;                               «рекомендуется», «не надо» вместо «должен»
  8. цитата не обрывается перед условием или исключением;         потерянное «за исключением…»
И у ответа в целом: исключение, стоящее в пункте сразу за процитированным правилом, не потеряно.
"""

import re
from difflib import SequenceMatcher

from .search import RE_SENT, split_parts, tokens

RE_MARK = re.compile(r"(^|\n)\s*(?:•|-|–|\d{1,2}[.)]|[a-zа-я][.)])\s+")
RE_PROHIBIT = re.compile(
    r"запрещ|нельзя|не допуска|недопустим|не может|не могут|не вправе|не разреша|не должн|не подлеж"
    r"|не\s+приступа|не\s+начина"  # «пока договор не подписан, команда к работам не приступает» — тот же запрет
)
RE_ALLOW = re.compile(r"(?<![а-яё])(можно|разрешает|разрешен|разреша|допускает|допустим|вправе|не\s+запрещ)")
RE_NOT = re.compile(r"(?<![а-яё])не\s+$")
# Снятая обязанность: «согласование не обязательно» при «согласование обязательно» в пункте
RE_WAIVE = re.compile(
    r"(?<![а-яё])(не\s+обязательн|необязательн|не\s+обязан|не\s+требуется|не\s+нужн|не\s+надо|незачем"
    r"|можно\s+(не\s|пропуст|опуст|обойт|без\s)|пропуска(ть|ется)|по\s+желанию|при\s+желании|на\s+сво\w+\s+усмотрени"
    r"|(при|по|в\s+случае)\s+необходимост)"
)
# Обязанность в цитате («должен», «обязательное согласование») и возможность в пересказе («может», «вправе»)
RE_DUTY = re.compile(
    r"(?<![а-яё])(должен|должна|должно|должны|обязан[аоы]?|обязательн[а-яё]*|необходимо|требуется|подлежит)(?![а-яё])"
)
RE_OPTION = re.compile(r"(?<![а-яё])(может|могут|можно|вправе)(?![а-яё])")
# Обязанность, ослабленная до совета: «должен согласовать» → «рекомендуется согласовать»
RE_ADVICE = re.compile(r"(?<![а-яё])(рекоменд\w*|желательн\w*|по\s+возможности|советуем|стоит\s+бы)")
# Обязанность, размытая оговоркой, даже если «должен» осталось: «как правило, должен», «по возможности согласует»,
# «это рекомендация, а не требование»
RE_SOFTEN = re.compile(
    r"(?<![а-яё])(как\s+правило|по\s+(мере\s+)?возможности|при\s+возможности|обычно|в\s+большинстве\s+случаев"
    r"|желательн\w*|рекоменд\w*|а\s+не\s+(требовани|обязанност))"
)
# Должности словами: «Логист», «Координатор департамента», «руководитель дивизиона». Термины вроде «CRM» — не роли.
RE_ROLE = re.compile(
    r"(?<![а-яё])(логист|координатор|архитектор|сметчик|юрист|бухгалтер|аналитик|инженер|администратор|исполнител"
    r"|руководител|менеджер|директор|специалист|заказчик|подрядчик|субподрядчик|поставщик|контрагент)[а-яё]*(?:\s+(по\s+[а-яё]{3,}|[а-яё]{3,}(?:а|я|ы|и|ов|ей|ии|ия)(?![а-яё])))?"
)
GENERIC_ROLE = ("руководител", "менеджер", "директор", "специалист")
# Срок с единицей: «3 рабочих дня», «12 рабочих часов», «60–90 минут»
RE_PERIOD = re.compile(
    r"\d+(?:[.,]\d+)?(?:\s*[-–]\s*\d+)?\s*(?:(рабоч|календарн)[а-яё]*\s+)?(дн|ден|сут|час|недел|месяц|лет|год|минут)"
)
# Срок словом без числа: «в течение недели», «в тот же день», «за сутки» вместо «в течение 3 рабочих дней»
RE_TIME_WORD = re.compile(
    r"(?<![а-яё])(дн[еяюи]|день|сут(ки|ок)|час(а|ов)?(?![а-яё])|недел|месяц|год(?![а-яё])|лет(?![а-яё])|минут)"
)
# Усилители: в регламенте «в течение 3 рабочих дней», в пересказе «всегда в течение 3 рабочих дней» — уже другое правило.
BOOSTERS = ("всегда", "никогда", "обязательн", "только", "исключительно", "строго", "категорически", "ни в коем случае")
# Условие или исключение: если цитата оборвана прямо перед ним, пересказ теряет половину правила.
RE_COND = re.compile(
    r"за исключением|исключени|кроме |если |только (при|после|с|в случае)|при условии|при наличии|при отсутствии"
    r"|в случае |не позднее|не ранее|не менее|не более"
)
RE_EXC_HEAD = re.compile(r"^\s*(исключени|кроме |за исключением|важно[:!]|при этом )", re.I)
# Числа словами: «двух условиях» — такое же число, как «2 условия». Формы «один» не считаем: «один из» — не число.
NUMERALS = {
    "два": 2,
    "две": 2,
    "двух": 2,
    "двум": 2,
    "двумя": 2,
    "три": 3,
    "трех": 3,
    "трем": 3,
    "тремя": 3,
    "четыре": 4,
    "четырех": 4,
    "четырем": 4,
    "четырьмя": 4,
    "пять": 5,
    "пяти": 5,
    "пятью": 5,
    "шесть": 6,
    "шести": 6,
    "семь": 7,
    "семи": 7,
    "восемь": 8,
    "восьми": 8,
    "девять": 9,
    "девяти": 9,
    "десять": 10,
    "десяти": 10,
    "двенадцать": 12,
    "двенадцати": 12,
    "пятнадцать": 15,
    "пятнадцати": 15,
    "двадцать": 20,
    "двадцати": 20,
    "тридцать": 30,
    "тридцати": 30,
}
ONE = {"один": 1, "одна": 1, "одно": 1, "одного": 1, "одной": 1, "одну": 1, "одним": 1, "одному": 1}
RE_WORD = re.compile(r"[а-яё]+")
# В цитате есть необходимое условие или запрет: тогда «только» и «обязательно» в пересказе — тот же смысл другими словами
# («смета не заводится до подписания договора» = «смета заводится только после подписания договора»).
RE_NEED = re.compile(
    r"(?<![а-яё])не\s+[а-яё]+\s+до(?![а-яё])|не\s+(ранее|раньше)|без\s.{0,80}?(?<![а-яё])не(?![а-яё])|запрещ|не допуска|не может"
    r"|не будет|должен|должна|должны|обязан|обязательн|необходим|услови|только|исключительно"
)


def _digits(text, one=True):
    """Числительные словами — цифрами: «не реже одного раза» → «не реже 1 раза»."""
    table = {**NUMERALS, **(ONE if one else {})}
    return RE_WORD.sub(lambda m: str(table[m.group(0)]) if m.group(0) in table else m.group(0), text)


def norm(s):
    s = RE_MARK.sub(" ", s.lower().replace("ё", "е"))  # маркеры списков модель обычно опускает
    s = re.sub(r"[«»\"'“”„]", "", s)
    s = re.sub(r"[–—−]", "-", s)
    return re.sub(r"\s+", " ", _digits(s)).strip(" .;:")


def quote_in(quote, text, min_ratio=0.95):
    """Цитата почти дословно есть в тексте: допускаются мелкие отличия (окончание, тире), не пересказ."""
    q, t = norm(quote), norm(text)
    if len(q) < 8:  # пустая или слишком короткая «цитата» ничего не подтверждает
        return False
    if q in t:
        return True
    parts = [p.strip(" .,;") for p in re.split(r"\.\.\.|…", q)]
    if len(parts) > 1:  # «А … Б» — каждая часть должна быть в тексте
        parts = [p for p in parts if len(p) >= 8]
        return bool(parts) and all(quote_in(p, text, min_ratio) for p in parts)
    # Цитата из нескольких предложений пункта, стоящих не подряд: каждое предложение должно быть в пункте дословно
    sents = [p.strip(" .,;") for p in re.split(r"(?<=[.!?;])\s+", q) if len(p.strip(" .,;")) >= 8]
    if len(sents) > 1 and all(norm(p) in t for p in sents):
        return True
    head, _, tail = q.partition(":")
    if tail and len(head) >= 4 and len(tail.strip()) >= 8 and head in t and quote_in(tail, text, min_ratio):
        return True  # «Обязательно: - пункт» — заголовок столбца таблицы и элемент, оба дословно из пункта
    m = SequenceMatcher(None, q, t, autojunk=False).find_longest_match(0, len(q), 0, len(t))
    window = t[max(0, m.b - m.a) : m.b - m.a + len(q) + 10]
    same = sum(b.size for b in SequenceMatcher(None, q, window, autojunk=False).get_matching_blocks())
    return same / len(q) >= min_ratio


def stance(s):
    """(запрет, разрешение) в тексте. «Не запрещается» — разрешение, «не допускается» — запрет, «нельзя не» — обязанность."""
    low = s.lower().replace("ё", "е")
    ban = any(
        not (m.group(0) in ("запрещ", "нельзя") and RE_NOT.search(low[: m.start()]))
        and not (m.group(0) == "нельзя" and re.match(r"\s+не(?![а-яё])", low[m.end() :]))
        for m in RE_PROHIBIT.finditer(low)
    )
    allow = any(m.group(0).startswith("не") or not RE_NOT.search(low[: m.start()]) for m in RE_ALLOW.finditer(low))
    return ban, allow


def prohibits(s):
    return stance(s)[0]


def flipped(text, quote):
    """Смысл перевёрнут: запрет есть только в одном из текстов, разрешение — при одном запрете в цитате, снятая обязанность."""
    qb, qa = stance(quote)
    tb, ta = stance(text)
    lt, lq = text.lower().replace("ё", "е"), quote.lower().replace("ё", "е")
    waived = bool(RE_WAIVE.search(lt)) and not RE_WAIVE.search(lq)
    # «РП должен создать смету» → «РП может создать смету»: обязанность стала возможностью
    soft = RE_OPTION.search(lt) or (RE_ADVICE.search(lt) and not RE_ADVICE.search(lq))
    optional = bool(RE_DUTY.search(lq)) and bool(soft) and not RE_DUTY.search(lt) and not qb
    hedged = bool(RE_DUTY.search(lq)) and bool(RE_SOFTEN.search(lt)) and not RE_SOFTEN.search(lq) and not qb
    return qb != tb or (ta and qb and not qa) or waived or optional or hedged or lost_negation(text, quote)


RE_NEG = re.compile(r"(?<![а-яё])не\s+([а-яё]{4,})")


def lost_negation(text, quote):
    """«смета не заводится» → «смета заводится»: в утверждении о том же предложении цитаты пропало «не» при слове."""
    lt = text.lower().replace("ё", "е")
    if re.search(r"(только|лишь)\s+после|не\s+ранее|не\s+раньше", lt):  # «не заводится до» = «только после»
        return False
    kept, own = {w[:5] for w in RE_NEG.findall(lt)}, set(tokens(text))
    for sent in split_parts(quote):
        ls, ts = sent.lower().replace("ё", "е"), set(tokens(sent))
        if (
            ts
            and len(own & ts) / len(ts) >= 0.6
            and any(w[:5] not in kept and re.search(rf"(?<![а-яё]){w[:5]}", lt) for w in RE_NEG.findall(ls))
        ):
            return True
    return False


def whole(quote, text):
    """Предложения пункта, из которых взята цитата: запрет в конце предложения («…запрещены») остаётся при ней,
    даже если модель оборвала цитату перед ним или выбросила «не»."""
    q = set(tokens(quote))
    part = lambda p: set(tokens(p)) or {""}
    return " ".join(
        p for p in split_parts(text) if q and max(len(q & part(p)) / len(q), len(q & part(p)) / len(part(p))) >= 0.6
    )


def numbers(s):
    """Числа текста: цифрами и словами («двух» = 2). Формы «один» не считаются: «один из вариантов» — не число."""
    low = s.lower().replace("ё", "е")
    return set(re.findall(r"\d+(?:[.,]\d+)?", s)) | {str(NUMERALS[w]) for w in RE_WORD.findall(low) if w in NUMERALS}


def abbrs(s):
    return set(re.findall(r"(?<![A-Za-zА-Яа-яЁё])[A-ZА-ЯЁ]{2,6}(?![A-Za-zА-Яа-яЁё])", s))


def term_table(glossary, skip=()):
    """Роли и термины глоссария для проверки: [(ключ, шаблон полного названия)], длинные названия первыми.

    Полное название узнаётся в любом падеже («руководителем проекта»); у сокращения один ключ — первая расшифровка
    (глоссарий заказчика идёт первым). Однословные названия и подразделения (skip) не берутся: их проверяют иначе.
    """
    table, keys = [], {}
    for g in glossary:
        abbr, words = g.get("abbr", ""), RE_WORD.findall((g.get("full") or "").lower().replace("ё", "е"))
        if not abbr or abbr in keys or abbr in skip or len(words) < 2:
            continue
        keys[abbr] = key = " ".join(words)
        rx = r"[\s-]+".join(w[: max(4, len(w) - 2)] + r"[а-яё]*" if len(w) > 4 else w for w in words)
        table.append((key, re.compile(r"(?<![а-яё])" + rx + r"(?![а-яё])")))
    return {"rx": sorted(set(table), key=lambda x: -len(x[0])), "abbr": keys}


def named(s, terms=None):
    """Сокращения и роли текста: «руководитель проекта» и «РП» дают один и тот же ключ."""
    found, low = set(), s.lower().replace("ё", "е")
    for key, rx in (terms or {}).get("rx", ()):
        if rx.search(low):
            found.add(key)
            low = rx.sub(
                " ", low
            )  # «технико-коммерческое предложение» не засчитывается ещё и как «коммерческое предложение»
    return found | {(terms or {}).get("abbr", {}).get(a, a) for a in abbrs(s)}


def roles(s, terms=None):
    """Роли текста: из глоссария (полное название и сокращение дают один ключ) и должности словами.

    Нужна, чтобы сравнивать роль утверждения с ролью его цитаты: в п. 16.1 ТД есть и «РП создаёт Заявку», и «отвечает
    Логист»; «за подписание договора отвечает руководитель проекта» — роль из соседнего предложения, не из цитаты.
    """
    found, low = set(), s.lower().replace("ё", "е")
    for key, rx in (terms or {}).get("rx", ()):
        if rx.search(low):
            if RE_ROLE.search(key):
                found.add(key)
            low = rx.sub(" ", low)
    table = (terms or {}).get("abbr", {})
    found |= {table[a] for a in abbrs(s) if RE_ROLE.search(table.get(a, ""))}
    for m in RE_ROLE.finditer(low):
        head, nxt = m.group(1), m.group(2)
        if head in GENERIC_ROLE:  # «менеджер», «руководитель» без уточнения — не должность: «менеджер должен…»
            if nxt:
                found.add(head + " " + nxt.replace("по ", "")[:5])
        else:
            found.add(head)
    return found


def periods(s):
    """Сроки текста как пары (рабочих или календарных — или пусто, единица): «3 рабочих дня» → («рабоч», «дн»)."""
    low = _digits(s.lower().replace("ё", "е"))
    same = {"ден": "дн", "лет": "год"}  # «2 лет» и «2 года» — одна единица
    return {(q, same.get(u, u)) for q, u in RE_PERIOD.findall(low)}


def foreign_period(text, src):
    """Срок утверждения, единицы которого нет в пункте: «календарных» вместо «рабочих», «недели» вместо «дней»."""
    have = periods(src)
    units, pairs = {u for _, u in have}, have
    if have and not periods(text) and RE_TIME_WORD.search(text.lower().replace("ё", "е")):
        return ["срок без числа"]
    return sorted(
        f"{q + ' ' if q else ''}{u}" for q, u in periods(text) if u not in units or (q and (q, u) not in pairs)
    )


# Срок с числом: «3 рабочих дня», «2 недели» — для сравнения разъяснения с пунктом
RE_TERM = re.compile(r"(\d+)\s*(?:[-–]\s*\d+\s*)?(?:(?:рабоч|календарн)[а-яё]*\s+)?(дн|ден|час|недел|месяц|лет|год)")


def _terms(s):
    same = {"ден": "дн", "лет": "год"}
    return {(int(n), same.get(u, u)) for n, u in RE_TERM.findall(_digits(s.lower().replace("ё", "е")))}


def contradicts(answer, clauses):
    """Разъяснение службы качества расходится с пунктом регламента: [(пункт, что расходится)].

    Заказчик (встреча 27.11): ответ службы качества не может противоречить регламенту, он только дополняет его;
    при расхождении нужно предупредить и сотрудника, и службу качества. Видим два вида расхождений: запрет против
    разрешения о том же предмете и другой срок в той же единице. Сравнивается предложение пункта, у которого больше
    всего общих слов с ответом, — иначе сравнивали бы с текстом о другом.
    """
    out, words = [], set(tokens(answer))
    a_ban, a_allow = stance(answer)
    a_terms = _terms(answer)
    for c in clauses:
        best = max(split_parts(c["text"]), key=lambda s: len(words & set(tokens(s))), default="")
        if len(words & set(tokens(best))) < 2:
            continue
        b_ban, b_allow = stance(best)
        if (b_ban and a_allow and not a_ban) or (a_ban and b_allow and not b_ban):
            out.append(
                (c, "в пункте запрет, а в ответе разрешение" if b_ban else "в пункте разрешение, а в ответе запрет")
            )
            continue
        c_terms = _terms(c["text"])
        units = {u for _, u in c_terms}
        other = sorted(f"{n} {u}" for n, u in a_terms if u in units and (n, u) not in c_terms)
        if other:
            out.append((c, "в ответе другой срок, чем в пункте"))
    return out


def boosters(s):
    low = s.lower().replace("ё", "е")
    return {b for b in BOOSTERS if re.search(rf"(?<![а-яё]){b}", low)}


# Граница срока или числа: «не менее чем за 3 рабочих дня» и «за 3 рабочих дня» — разные правила.
BOUNDS = {
    "нижняя": r"не\s+менее|не\s+меньше|минимум|как\s+минимум|по\s+меньшей\s+мере|не\s+реже",
    "верхняя": r"не\s+более|не\s+больше|максимум|не\s+дольше|не\s+чаще|не\s+превыша",
    "крайний срок": r"не\s+позднее|не\s+позже|самое\s+позднее|в\s+течение",
    "не раньше": r"не\s+ранее|не\s+раньше|самое\s+раннее",
}


def lost_bounds(text, quote):
    """Границы числа из цитаты, которых нет в утверждении: [«нижняя», …]. Пустой список — границы сохранены."""
    q, t = quote.lower().replace("ё", "е"), text.lower().replace("ё", "е")
    if not numbers(q) or not numbers(t) & numbers(q):  # граница важна там, где утверждение повторяет число цитаты
        return []
    return [k for k, rx in BOUNDS.items() if re.search(rx, q) and not re.search(rx, t)]


# Направление и событие срока: «за 2 недели до подачи конкурса», «в течение 3 дней после подписания договора»
RE_DIR = re.compile(r"(?<![а-яё])(до|после|с\s+момента|со\s+дня|с\s+даты)\s+(?=[а-яё])")
# Оговорка, которая размывает точный срок или число: «примерно 3 дня» при «3 рабочих дня» в пункте
RE_HEDGE = re.compile(r"(?<![а-яё])(примерно|приблизительно|ориентировочно|около|порядка|где-то)(?![а-яё])")
# Составное условие: «без подписанного договора и согласованной сметы» — обе части обязательны
RE_CONJ = re.compile(
    r"(?<![а-яё])(без|при\s+наличии|при\s+отсутствии|после|до)\s+((?:[а-яё]+\s+){0,2}?[а-яё]+)\s+и\s+"
    r"((?:[а-яё]{3,}\s+)?[а-яё]{3,})"  # вторая часть — слова от трёх букв: предлог «с» в неё не входит
)


def _anchors(s):
    """Сроки текста с направлением: {(«до» или «после», основы двух слов события)}."""
    low = _digits(s.lower().replace("ё", "е"))
    out = set()
    for m in RE_DIR.finditer(low):
        ev = tokens(low[m.end() : m.end() + 60])[:2]
        if ev:
            out.add(("до" if m.group(1) == "до" else "после", frozenset(ev)))
    return out


def shifted_term(text, quote):
    """Срок с тем же числом, но с другим направлением или событием; иначе пустая строка.

    «за 2 недели до подачи конкурса» → «через 2 недели после подачи конкурса» или «за 2 недели до старта работ»:
    число верное, правило другое. Сверяем только там, где утверждение повторяет срок цитаты; событие, которое
    в цитате стоит и с «до», и с «после», не сверяем — направление там решает не одно слово.
    """
    if not _terms(text) & _terms(quote):
        return ""
    have = _anchors(quote)
    if not have:
        return ""
    for d, ev in _anchors(text):
        near = [h for h in have if h[1] & ev]
        if not near:
            return "срок привязан к событию не из цитаты"
        if all(h[0] != d for h in near):
            return "направление срока перевёрнуто: «до» и «после»"
    return ""


def added_hedge(text, src):
    """«Примерно», «около» в утверждении при точном сроке или числе в пункте."""
    return bool(RE_HEDGE.search(text.lower())) and not RE_HEDGE.search(src.lower()) and bool(numbers(text))


def or_for_and(text, quote):
    """«Или» в утверждении, которого нет в цитате: «без договора и сметы» → «без договора или сметы» — условие
    ослаблено. Цитата с «или» не сверяется: там перечислены варианты."""
    rx = r"(?<![а-яё])или(?![а-яё])"
    return bool(re.search(rx, text.lower())) and not re.search(rx, quote.lower())


RE_CAVEAT = re.compile(
    r"(?<![а-яё])(если|за\s+исключением|кроме|при\s+условии|при\s+наличии|при\s+отсутствии|в\s+случае)\s+([^.;:]{3,80})"
)


def lost_caveat(text, quote):
    """Оговорка цитаты, о которой утверждение молчит: ни одного из первых слов условия («если иное не согласовано
    с Директором…») в нём нет. Сверяется смысл, а не слово-маркер: «по гарантийному письму» вместо «в случае работы
    по гарантийному письму» — та же оговорка. Иначе пустая строка."""
    lq, said = quote.lower().replace("ё", "е"), set(tokens(text))
    for m in RE_CAVEAT.finditer(lq):
        need = set(tokens(m.group(2))[:3])
        if need and not need & said:
            return (m.group(1) + " " + m.group(2))[:60].strip()
    return ""


def lost_conjunct(text, quote):
    """Часть составного условия цитаты, которой нет в утверждении: «без договора и согласованной сметы» → «без
    договора». Утверждение без первой части не сверяем: оно говорит о другом. Иначе пустая строка."""
    said = set(tokens(text))
    for m in RE_CONJ.finditer(quote.lower().replace("ё", "е")):
        first, second = set(tokens(m.group(2))), set(tokens(m.group(3)))
        if first and second and first & said and not second & said:
            return m.group(0).strip()
    return ""


def cut_condition(quote, text):
    """Остаток того же предложения или элемента перечня после цитаты, если в нём условие; иначе пустая строка."""
    q, t = norm(quote), norm(text)
    at = t.find(q)
    if at < 0 or len(q) < 8:
        return ""
    end, pos, stop = at + len(q), 0, len(t)
    for part in RE_SENT.split(text):  # границы — по исходному тексту: norm склеивает строки и элементы перечня
        u = norm(part) if part and part.strip() else ""
        k = t.find(u, pos) if u else -1
        if k < 0:
            continue
        if k + len(u) >= end:
            stop = k + len(u)
            break
        pos = k + len(u)
    rest = t[end:stop].strip(" ,;:-()")
    return rest if len(rest) >= 12 and RE_COND.search(rest) else ""


def lost_exception(claims, clause):
    """Исключение, которое в пункте стоит сразу за процитированным правилом, но в ответ не попало; иначе пустая строка.

    «Работы без договора запрещены. Исключение – гарантийное письмо…»: пересказ одного запрета без исключения
    формально верен и по существу вводит в заблуждение. Заказчик просил условия и исключения сохранять.
    """
    sents = split_parts(clause["text"])
    said = set(tokens(" ".join(c.get("text", "") + " " + c.get("quote", "") for c in claims)))
    for k in range(1, len(sents)):
        if not RE_EXC_HEAD.match(sents[k]):
            continue
        rule_quoted = any(
            norm(c.get("quote", ""))[:40] and norm(c.get("quote", ""))[:40] in norm(sents[k - 1]) for c in claims
        )
        need = set(tokens(sents[k]))
        if rule_quoted and need and len(need & said) / len(need) < 0.5:
            return sents[k]
    return ""


def review(claims, by_id, unit=None, question="", allowed=None, terms=None, units=()):
    """Нарушения по каждому утверждению: [[...], [...]] той же длины, что claims. Пустой список — утверждение чисто.

    terms — таблица ролей и терминов (term_table), units — коды подразделений: их модель может назвать сама.
    Вопрос сотрудника источником не считается: «Да, за 5 рабочих дней» на вопрос «можно за 5 дней?» при «3 рабочих
    дней» в пункте — согласие с ошибочной посылкой, а не ответ."""
    out = []
    for c in claims:
        problems, ids = [], c.get("cite", [])
        if not ids or any(x not in by_id or (allowed is not None and x not in allowed) for x in ids):
            out.append(["ссылка на пункт, которого нет в выдаче"])
            continue
        cited, text, quote = [by_id[x] for x in ids], c.get("text", ""), c.get("quote", "")
        # «согласно п. 33.1» — не выдумка: номер пункта и заголовки входят в источник
        src = " ".join(x["text"] + " " + x["crumb"] + " " + x.get("ref", "") for x in cited)
        if not any(quote_in(quote, x["text"]) for x in cited):
            problems.append("цитаты нет в указанном пункте")
        full = " ".join(whole(quote, x["text"]) for x in cited)
        cut_ban = prohibits(full) and not prohibits(quote) and not prohibits(text)  # цитата оборвана перед «…запрещены»
        if (
            flipped(text, quote) or cut_ban or lost_negation(text, full)
        ):  # «можно» вместо «нельзя» — самая опасная ошибка
            problems.append("смысл расходится с цитатой: запрет, разрешение или обязанность не совпадают")
        ct, qt = set(tokens(text)), set(tokens(quote))
        if ct and len(ct & qt) / len(ct) < 0.3:
            problems.append("утверждение не опирается на свою цитату")
        extra = numbers(text) - numbers(src)
        if extra:
            problems.append(f"числа не из источника: {sorted(extra)}")
        extra = named(text, terms) - named(src, terms) - set(units)
        if extra:
            problems.append(f"роли и сокращения не из источника: {sorted(extra)}")
        elif roles(text, terms) - roles(src, terms):
            problems.append(f"роль не из пункта: {sorted(roles(text, terms) - roles(src, terms))}")
        else:
            # Подмена исполнителя: цитата называет одну роль, утверждение — другую, взятую из соседнего предложения
            # пункта («отвечает Логист» → «отвечает руководитель проекта»). Роль без исполнителя в цитате не сверяем.
            said = roles(quote, terms)
            own = roles(text, terms) - said
            if own and said:
                problems.append(f"роль не из цитаты: {sorted(own)}")
        extra = foreign_period(text, src)
        if extra:
            problems.append(f"единица срока не из пункта: {extra}")
        if unit and any(x["unit"] != unit for x in cited):
            problems.append("пункт другого подразделения")
        extra = boosters(text) - boosters(src)
        if RE_NEED.search(quote.lower().replace("ё", "е")):  # «не заводится до подписания» = «только после подписания»
            extra -= {"только", "обязательн"}
        if extra:
            problems.append(f"усиление, которого нет в пункте: {sorted(extra)}")
        lost = lost_bounds(text, quote)
        if lost:  # «не менее чем за 3 рабочих дня» → «за 3 рабочих дня»: срок тот же, правило другое
            problems.append(f"потеряна граница числа: {', '.join(lost)} (в цитате она есть)")
        shift = shifted_term(text, quote)
        if shift:  # «до подачи конкурса» → «после подачи конкурса» или «до старта работ»
            problems.append(shift)
        if added_hedge(text, src):
            problems.append("оговорка «примерно», которой нет в пункте")
        gone = lost_conjunct(text, quote)
        if gone:  # «без договора и согласованной сметы» → «без договора»
            problems.append(f"выпала часть составного условия: «{gone}»")
        if or_for_and(text, quote):
            problems.append("«или» там, где в пункте его нет: условие ослаблено")
        caveat = "" if gone else lost_caveat(text, quote)
        if caveat:  # «если иное не согласовано…» пропало из пересказа
            problems.append(f"из пересказа выпала оговорка пункта: «{caveat}»")
        if not problems:  # цитата на месте — проверяем, не оборвана ли она перед условием
            rest = next((r for x in cited if (r := cut_condition(quote, x["text"]))), "")
            said = set(tokens(text + " " + quote))
            need = set(tokens(rest))
            if rest and need and len(need & said) / len(need) < 0.5:
                problems.append(f"цитата обрывается перед условием: «{rest[:80]}»")
        out.append(problems)
    return out


def check(claims, by_id, unit=None, question="", allowed=None, terms=None, units=()):
    """Плоский список нарушений вида «номер: что не так»; пустой список — ответ можно показывать целиком."""
    if not claims:
        return ["нет утверждений"]
    per = review(claims, by_id, unit, question, allowed, terms, units)
    return [f"{i}: {p}" for i, ps in enumerate(per, 1) for p in ps]


def lead_ok(lead, claims, by_id, question="", terms=None, units=()):
    """Фраза-ответ модели («Коротко: …») допустима, если не добавляет ничего сверх проверенных утверждений.

    Числа, роли и усилители — только из процитированных пунктов; запрет и разрешение согласованы с цитатами;
    не меньше половины слов фразы есть в утверждениях или цитатах.
    """
    if not lead or len(lead) > 200 or not claims:
        return False
    src = " ".join(by_id[x]["text"] + " " + by_id[x]["crumb"] for c in claims for x in c.get("cite", []) if x in by_id)
    body = " ".join(c.get("text", "") + " " + c.get("quote", "") for c in claims)
    if numbers(lead) - numbers(src) or named(lead, terms) - named(src, terms) - set(units):
        return False
    if boosters(lead) - boosters(src):
        return False
    quotes = " ".join(c.get("quote", "") for c in claims)
    said = roles(quotes, terms)
    if (said and roles(lead, terms) - said) or roles(lead, terms) - roles(src, terms) or foreign_period(lead, src):
        return False  # «Договор подписывает руководитель проекта», когда в цитате — Логист
    full = " ".join(
        whole(c.get("quote", ""), by_id[x]["text"]) for c in claims for x in c.get("cite", []) if x in by_id
    )
    if (
        flipped(lead, quotes)
        or (prohibits(full) and not prohibits(quotes) and not prohibits(lead))
        or lost_negation(lead, full)
    ):
        return False
    yes = re.match(r"\s*да\b", lead.lower()) and re.search(r"можно ли|разрешено ли|допускается ли", question.lower())
    if (
        yes and stance(quotes + " " + full)[0] and not stance(quotes + " " + full)[1]
    ):  # «Да» на «можно ли…» при одном запрете в пункте
        return False
    lt = set(tokens(lead))
    return bool(lt) and len(lt & set(tokens(body))) / len(lt) >= 0.5
