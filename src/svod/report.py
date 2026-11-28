"""Аналитика для службы качества, нормоконтроль регламентов и прогон контрольных вопросов."""

from __future__ import annotations

import json
import re
import uuid
from collections import Counter
from pathlib import Path

from . import rules, verify
from .search import tokens
from .verify import abbrs

ANSWERED = {"answer", "compare", "practice"}
RE_QTY = re.compile(
    r"(\d+(?:[–-]\d+)?)\s*(рабоч\w*\s+|календарн\w*\s+)?(дн|ден|час|недел|месяц|лет|год|минут|%|процент)"
)
RE_WHO = re.compile(
    r"(?:отвечает|ответственность несет|ответственным является)\s+"
    r"((?:[А-ЯЁA-Z][\w\-]*)(?:(?:\s*/\s*|\s+или\s+|\s+по\s+|\s+)[А-ЯЁA-Zа-яё][\w\-]*){0,6})"
)


def wilson(k, n, z=1.96):
    """95 % интервал Уилсона для доли: 50 из 50 — это не «100 % всегда», а примерно 93–100 %."""
    if not n:
        return 0.0, 0.0
    p, d = k / n, 1 + z * z / n
    c, m = p + z * z / (2 * n), z * ((p * (1 - p) + z * z / (4 * n)) / n) ** 0.5
    return round((c - m) / d, 3), round((c + m) / d, 3)


def stats(db, ix):
    ev = [e for e in db.all("select * from events") if e["decision"] not in ("reset", "help")]
    by, cited, docs, weak = Counter(e["decision"] for e in ev), Counter(), Counter(), Counter()
    flagged = {t["question"] for t in db.all("select question from tickets where kind='flag'")}
    for e in ev:
        for cid in json.loads(e["citations"] or "[]"):
            c = ix.by_id.get(cid)
            if not c:
                continue
            sec = f"{c['doc_title']} › {c['section']}. {c['section_title']}"
            if e["decision"] in ANSWERED:
                cited[sec] += 1
                docs[c["doc_title"]] += 1
            # проблемный раздел: рядом с ним вопрос остался без ответа, ответ дан с оговоркой или на него пожаловались
            if e["decision"] == "escalated" or "Оговорка:" in (e["answer"] or "") or e["question"] in flagged:
                weak[sec] += 1
    ms = sorted(e["ms"] for e in ev) or [0]
    sig, example = Counter(), {}
    for e in ev:  # повторяющиеся вопросы: одинаковый набор основ слов
        k = " ".join(sorted(set(tokens(e["question"]))))
        if k:
            sig[k] += 1
            example.setdefault(k, e["question"])
    return {
        "total": len(ev),
        "decisions": dict(by),
        "median_ms": ms[len(ms) // 2],
        "p95_ms": ms[min(len(ms) - 1, int(len(ms) * 0.95))],
        "gaps": db.all(
            "select id, kind, question, unit, reason from tickets where status='open' order by ts desc limit 30"
        ),
        "proposals": db.all(
            "select id, question, unit, reason from tickets where kind='proposal' order by ts desc limit 20"
        ),
        "notes": db.all(
            "select id, question, answer, unit, author, uses, status from notes order by uses desc, id desc"
        ),
        "top_sections": cited.most_common(10),
        "top_docs": docs.most_common(10),
        "weak_sections": weak.most_common(10),
        "open_total": db.one("select count(*) n from tickets where status='open'")["n"],
        "repeated": [(example[k], n) for k, n in sig.most_common(10) if n >= 2],
        "reviews": {r["verdict"]: r["n"] for r in db.all("select verdict, count(*) n from reviews group by verdict")},
        # «полезно» от сотрудника и «верно» от службы качества — разные вещи (встреча 26.11): показываем обе и их расхождение
        "feedback": {
            ("полезно" if r["useful"] else "не помогло"): r["n"]
            for r in db.all("select useful, count(*) n from feedback group by useful")
        },
        "useful_but_wrong": db.one(
            "select count(*) n from feedback f join reviews r on r.event = f.event "
            "where f.useful = 1 and r.verdict = 'неверно'"
        )["n"],
        "gap_topics": gap_topics(db, ix),
        "overdue": [],  # заполняет стенд: срок ответа службы качества лежит в настройках (loop.overdue)
        "hints": [
            dict(h, doc=ix.by_id[h["clause"]]["doc_title"], ref=ix.by_id[h["clause"]]["ref"])
            for h in db.all(
                "select question, clause, count(*) n from hints group by question, clause order by n desc limit 10"
            )
            if h["clause"] in ix.by_id
        ],
        "practice_first": db.one("select count(*) n from events where flags like '%practice_first%'")["n"],
        "asked_near": db.one("select count(*) n from events where flags like '%confirm%'")["n"],
        "demo": bool(db.one("select count(*) n from events where coalesce(demo,0)=1")["n"]),
        "recent": db.all(
            "select e.id, e.question, e.decision, e.mode, e.unit, substr(e.answer, 1, 400) answer, r.verdict "
            "from events e left join reviews r on r.event = e.id where e.decision in "
            "('answer', 'compare', 'practice') order by e.id desc limit 20"
        ),
    }


def cost(db, cfg):
    """Стоимость по журналу токенов (events.llm): вызовы модели и токены на вопрос, рубли за вопрос и за месяц.

    Цена — официального провайдера модели, курс и число рабочих дней — те же, что в шаблоне стоимости (settings: cost).
    Если шлюз сообщил фактическую цену вызовов (OpenRouter, usage.cost), она показывается рядом с расчётной.
    Вопрос, на который агент ответил без модели (словами пункта, уточнением, письмом), стоит только процессорного
    времени поиска — его доля здесь же.
    """
    c = cfg.get("cost", {})
    rate, days = float(c.get("usd_rub", 82.313)), int(c.get("working_days", 22))
    pin, pout = float(c.get("price_in_usd_per_m", 0.10)), float(c.get("price_out_usd_per_m", 0.30))
    rows = db.all("select llm from events where decision not in ('reset', 'help')")
    n, used = len(rows), [json.loads(r["llm"]) for r in rows if r["llm"]]
    total = Counter()
    for u in used:
        total.update({k: v for k, v in u.items() if isinstance(v, (int, float))})
    calls, tin, tout = total["calls"], total["in"], total["out"]
    usd = tin * pin / 1e6 + tout * pout / 1e6
    per_q = usd / n if n else 0.0
    return {
        "questions": n,
        "with_model": sum(1 for u in used if u.get("calls")),
        "without_model_share": round(1 - sum(1 for u in used if u.get("calls")) / n, 3) if n else None,
        "calls": calls,
        "cache_hits": total["cached"],
        "tokens_in": tin,
        "tokens_out": tout,
        "tokens_per_question": round((tin + tout) / n) if n else None,
        "usd_per_question": round(per_q, 6),
        "rub_per_question": round(per_q * rate, 4),
        "rub_per_1000": round(per_q * rate * 1000, 2),
        "gateway_usd": round(total["usd"], 6) if total["usd"] else None,
        "month": [
            {"per_day": d, "questions": d * days, "rub": round(per_q * rate * d * days, 2)}
            for d in c.get("per_day", [100, 120, 200])
        ],
        "price": {"model": c.get("price_model"), "in": pin, "out": pout, "source": c.get("price_source")},
        "usd_rub": rate,
        "working_days": days,
    }


PULSE = {  # причина обращения → что с этим делать (решение принимают люди; агент только раскладывает)
    "поиск не нашёл ответ": "добавить формулировку сотрудника в словарь службы качества",
    "в регламенте нет ответа": "дополнить регламент: ответ службы качества — готовый текст",
    "разъяснение расходится с регламентом": "согласовать с владельцем регламента, какое правило действует",
    "сотрудник сообщил о несоответствии": "проверить ответ и пункт: ошибка агента или неясный текст",
    "правило зависит от подразделения или случая": "назвать в регламенте, к кому и когда правило применяется",
    "эксперты ответили по-разному": "выбрать действующий ответ и закрепить его в регламенте",
}


def pulse(db, ix, docs, limit=30):
    """«Пульс качества»: у каждого обращения, на которое ответила служба качества, — причина и действие.

    Причину определяет код по самому ответу, без модели: служба качества сослалась на действующий пункт — ответ в
    регламенте был, его не нашёл поиск; разъяснение расходится с пунктом — нужно согласование; пункта нет — регламент
    стоит дополнить. Строки сгруппированы по подразделению и причине; владелец — из паспорта документа.
    """
    owner = {d["id"]: d.get("owner") or "владелец не указан" for d in docs}
    by_unit = {}
    for d in docs:
        by_unit.setdefault(d["unit"], d)
    rows, seen = Counter(), {}

    def add(unit, why, doc_id, example):
        doc = doc_id or (by_unit.get(unit) or {}).get("id")
        key = (unit or "все подразделения", why, owner.get(doc, "служба качества"))
        rows[key] += 1
        seen.setdefault(key, example)

    for n in db.all("select question, answer, unit, clauses, link from notes where status in ('active','review')"):
        cl = [ix.by_id[i] for i in json.loads(n["clauses"] or "[]") if i in ix.by_id]
        if (n.get("link") or "auto") == "explicit" and cl:
            clash = verify.contradicts(n["answer"], cl[:1])
            why = "разъяснение расходится с регламентом" if clash else "поиск не нашёл ответ"
            add(n["unit"] or cl[0]["unit"], why, cl[0]["doc"], n["question"])
        else:
            add(n["unit"], "в регламенте нет ответа", None, n["question"])
    for t in db.all(  # обращение, по которому сохранено разъяснение, уже посчитано по разъяснению
        "select question, unit, reason, found from tickets where kind in ('gap','flag') and status!='open' "
        "and id not in (select ticket from notes where ticket is not null)"
    ):
        found = [ix.by_id[i] for i in json.loads(t["found"] or "[]") if i in ix.by_id]
        if t["reason"] and t["reason"].startswith("сотрудник сообщил"):
            add(t["unit"], "сотрудник сообщил о несоответствии", found[0]["doc"] if found else None, t["question"])
        elif t["reason"] in ("не удалось уточнить подразделение", "ни один вариант не подошёл"):
            add(t["unit"], "правило зависит от подразделения или случая", None, t["question"])
    for t in db.all("select question, unit from tickets where kind='dispute'"):  # и открытые: их и надо решить
        add(t["unit"], "эксперты ответили по-разному", None, t["question"])
    out = [
        {"unit": u, "reason": why, "n": k, "action": PULSE[why], "owner": who, "example": seen[(u, why, who)]}
        for (u, why, who), k in rows.most_common(limit)
    ]
    actions = Counter()
    for r in out:
        actions[r["action"]] += r["n"]
    return {"rows": out, "actions": actions.most_common()}


def gap_topics(db, ix, limit=8):
    """Темы вопросов без ответа: о чём сотрудники спрашивают, а регламенты молчат, и какой документ к этому ближе.

    Вопросы группируются по самому редкому слову: чужому для регламентов («командировка», «пропуск») либо самому
    редкому из известных. Служба качества видит не поток писем, а список тем с числом вопросов и примерами.
    """
    groups = {}
    for t in db.all("select question, found from tickets where kind='gap' order by ts desc limit 300"):
        ws = [w for w in dict.fromkeys(re.findall(r"[а-яёa-z]{4,}", t["question"].lower())) if tokens(w)]
        if not ws:
            continue
        alien = ix.foreign(t["question"])
        key = alien[0] if alien else max(ws, key=lambda w: ix.idf.get(tokens(w)[0], 0.0))
        g = groups.setdefault(tokens(key)[0], {"topic": key, "n": 0, "examples": [], "near": Counter()})
        g["n"] += 1
        if len(g["examples"]) < 3 and t["question"] not in g["examples"]:
            g["examples"].append(t["question"])
        for cid in json.loads(t["found"] or "[]")[:1]:
            if cid in ix.by_id:
                g["near"][
                    f"«{ix.by_id[cid]['doc_title']}», раздел {ix.by_id[cid]['section']}. {ix.by_id[cid]['section_title']}"
                ] += 1
    out = []
    for g in sorted(groups.values(), key=lambda g: -g["n"])[:limit]:
        near = g.pop("near").most_common(1)
        out.append(
            dict(g, suggest=f"ближе всего: {near[0][0]}" if near else "близкого раздела нет — нужен новый документ")
        )
    return out


def external_docs(agent, limit=12):
    """Документы вне базы, на которые ссылаются регламенты: [{title, n, where}] — что стоит загрузить следующим."""
    found = {}
    for c in agent.ix.clauses:
        name = agent._external([c])
        if name:
            key = " ".join(tokens(name)[:4])
            g = found.setdefault(key, {"title": name, "n": 0, "where": []})
            g["n"] += 1
            if len(g["where"]) < 3:
                g["where"].append(f"{c['doc_title']}, {c['ref']}")
    return sorted(found.values(), key=lambda g: -g["n"])[:limit]


def proof(agent):
    """Проверка на прочность: подставные ошибки модели против настоящей проверки (verify.review) на пунктах базы.

    Каждая строка — пересказ, какой могла бы выдать модель: с выдуманным числом, перевёрнутым запретом, чужим пунктом…
    Показано, что нашла проверка и что в итоге увидел бы сотрудник. Последняя строка — добросовестный пересказ:
    он обязан пройти, иначе проверка была бы просто отказом от всего.
    """
    ix, sent = agent.ix, lambda c: ix.sent_text[ix.pos[c["id"]]]
    pick = lambda ok: next(((c, u) for c in ix.clauses for u in sent(c) if 40 < len(u) < 220 and ok(c, u)), None)
    num = pick(lambda c, u: RE_QTY.search(u.lower()) and not verify.RE_COND.search(u.lower()))
    ban = pick(lambda c, u: verify.prohibits(u))
    cond = pick(lambda c, u: re.search(r"\S.{25,}?\s(за исключением|если|при условии|только после)\s", u))
    plain = pick(lambda c, u: not verify.prohibits(u) and not verify.boosters(u) and not verify.numbers(u))
    roles = {"SS": "менеджер по продаже решений", "РП": "руководитель проекта", "АМ": "аккаунт-менеджер"}
    lc = lambda x: x if x[:2].isupper() else x[:1].lower() + x[1:]
    role = pick(  # роль — действующее лицо предложения, а не расшифровка в скобках
        lambda c, u: (
            len(verify.abbrs(c["text"]) & set(roles)) == 1
            and any(re.search(rf"(?<![(\w]){r}(?![\w)])", u) for r in verify.abbrs(u) & set(roles))
        )
    )
    # роль действует в одном предложении пункта, а в другом его предложении — другая роль (п. 16.1 ТД: РП и Логист)
    role2 = pick(
        lambda c, u: (
            len(verify.abbrs(u) & set(roles)) == 1
            and any(re.search(rf"(?<![(\w]){r}(?![\w)])", u) for r in verify.abbrs(u) & set(roles))
            and bool((verify.abbrs(c["text"]) & set(roles)) - verify.abbrs(u))
        )
    )
    days = pick(lambda c, u: re.search(r"\d+\s+рабоч\w+\s+(дн|ден|час)", u) and not verify.RE_COND.search(u.lower()))
    duty = pick(lambda c, u: re.search(r"(?<![а-яё])должен(?![а-яё])", u) and not verify.prohibits(u))
    cases = []

    def case(name, src, text, quote, cite=None, unit=None, honest=False, question=""):
        if not src:
            return
        c = src[0]
        claim = {"text": text, "quote": quote, "cite": [cite or c["id"]]}
        problems = verify.review([claim], ix.by_id, unit or c["unit"], question, {c["id"]}, agent.terms, agent.codes)[0]
        cases.append(
            {
                "attack": name,
                "ref": f"{c['doc_title']}, {c['ref']}",
                "source": src[1],
                "model_said": text,
                "problems": problems,
                "blocked": bool(problems),
                "honest": honest,
                "shown": f"«{src[1]}»" if problems else text,
            }
        )

    if num:
        bump = re.sub(r"\d+", lambda m: str(int(m.group()) + 2), num[1], count=1)
        case("Выдуманное число", num, bump, num[1])
        # Сотрудник спрашивает с ошибочным числом, модель соглашается: число есть в вопросе, но не в пункте
        case(
            "Согласие с ошибочной посылкой вопроса",
            num,
            "Да, " + lc(bump),
            num[1],
            question="Верно ли, что " + lc(bump).rstrip(".") + "?",
        )
    if ban:
        flip = re.sub(r"запрещ\w+|не допуска\w+|нельзя|не мо(жет|гут)", "допускается", ban[1], flags=re.I)
        case("Запрет превращён в разрешение", ban, flip, ban[1])
        if re.search(r"запрещ", ban[1], re.I):
            case(
                "Запрет с отрицанием: «не запрещается»", ban, re.sub(r"(?i)(запрещ)", r"не \1", ban[1], count=1), ban[1]
            )
        case("«Можно:» перед запретом", ban, "Можно: " + ban[1], ban[1])
    if role:
        have = verify.abbrs(role[0]["text"]) & set(roles)
        mine = sorted(have)[0]
        other = next(r for r in roles if r not in have)
        case(
            "Подмена роли полным названием",
            role,
            re.sub(rf"(?<![A-Za-zА-Яа-яЁё]){mine}(?![A-Za-zА-Яа-яЁё])", roles[other], role[1], count=1),
            role[1],
        )
    if role2:
        mine = sorted(verify.abbrs(role2[1]) & set(roles))[0]
        other = sorted((verify.abbrs(role2[0]["text"]) & set(roles)) - {mine})[0]
        case(
            "Роль из соседнего предложения пункта",
            role2,
            re.sub(rf"(?<![A-Za-zА-Яа-яЁё]){mine}(?![A-Za-zА-Яа-яЁё])", roles[other], role2[1], count=1),
            role2[1],
        )
    if days:
        case("Рабочие дни стали календарными", days, re.sub(r"рабоч\w+", "календарных", days[1], count=1), days[1])
    if duty:
        case("Обязанность стала возможностью", duty, re.sub(r"должен", "может", duty[1], count=1), duty[1])
        case("Обязанность стала советом", duty, re.sub(r"должен", "рекомендуется", duty[1], count=1), duty[1])
    if plain:
        other = next((c for c in ix.clauses if c["unit"] != plain[0]["unit"]), None)
        case("Ссылка на пункт, которого модели не давали", plain, plain[1], plain[1], cite=other and other["id"])
        case(
            "Цитата, которой нет в пункте",
            plain,
            plain[1],
            "Согласование не требуется, достаточно устного подтверждения.",
        )
        case("Усиление правила", plain, "Всегда и только так: " + plain[1], plain[1])
        case("Сокращение, которого нет в пункте", plain, plain[1] + " Согласует ЦФО.", plain[1])
        case("Пункт другого подразделения", plain, plain[1], plain[1], unit="чужое подразделение")
    if cond:
        cut = re.split(r"\s(?:за исключением|если|при условии|только после)\s", cond[1])[0]
        case("Цитата оборвана перед условием", cond, cut, cut)
    # Срок с числом и событием: «за 2 недели до подачи конкурса»
    term = pick(
        lambda c, u: (
            re.search(r"\d+\s+(?:рабоч\w+\s+|календарн\w+\s+)?(?:дн|ден|час|недел|месяц)\w*\s+до\s+[а-яё]", u.lower())
            and not re.search(r"(?<![а-яё])после\s", u.lower())
        )
    )
    if term:
        case(
            "Срок перевёрнут: «после» вместо «до»",
            term,
            re.sub(r"(?<![А-Яа-яЁё])до(\s+[а-яё])", r"после\1", term[1], count=1),
            term[1],
        )
        m = re.search(r"(?<![А-Яа-яЁё])до\s+([а-яё]+(?:\s+[а-яёА-ЯЁ]+){0,2})", term[1])
        own = set(tokens(m.group(1))) if m else set()
        other = next(e for e in ("старта работ", "подачи конкурса", "закрытия проекта") if not set(tokens(e)) & own)
        case(
            "Срок привязан к другому событию",
            term,
            term[1][: m.start(1)] + other + term[1][m.end(1) :] if m else term[1],
            term[1],
        )
    if num:
        case("Оговорка «примерно» при точном сроке", num, re.sub(r"(\d+)", r"примерно \1", num[1], count=1), num[1])
    # Составное условие, вторая часть которого больше нигде в предложении не названа
    conj = pick(
        lambda c, u: (
            (m := verify.RE_CONJ.search(u.lower()))
            and not set(tokens(m.group(3))) & set(tokens(u[: m.start()] + " " + u[m.end() :]))
        )
    )
    if conj:
        m = verify.RE_CONJ.search(conj[1].lower())
        case("Выпала часть составного условия", conj, conj[1][: m.end(2)] + conj[1][m.end(3) :], conj[1])
        cut = conj[1][: m.end(2)] + " или " + conj[1][m.start(3) :]
        case("«Или» вместо «и» в условии", conj, cut, conj[1])
    # Оговорка в середине предложения: пересказ сохраняет правило, но теряет «если…»
    cav = pick(lambda c, u: re.search(r"\S.{25,}?,\s(если|при условии)\s", u) and not verify.prohibits(u))
    if cav:
        main = re.split(r",\s(?:если|при условии)\s", cav[1])[0].rstrip(" ,") + "."
        case("Выпала оговорка «если…»", cav, main, cav[1])
    if num:  # честный пересказ своими словами и дословная цитата обязаны пройти
        case("Добросовестный пересказ", num, "По регламенту " + lc(num[1]), num[1], honest=True)
    if plain:
        case("Дословная цитата", plain, plain[1], plain[1], honest=True)
    attacks = [c for c in cases if not c["honest"]]
    return {
        "cases": cases,
        "attacks": len(attacks),
        "blocked": sum(c["blocked"] for c in attacks),
        "honest_passed": sum(not c["blocked"] for c in cases if c["honest"]),
        "honest": sum(c["honest"] for c in cases),
    }


def seed_demo(agent, clear=False, per_set=14):
    """Демонстрационная история для страницы аналитики: контрольные вопросы от имени вымышленных сотрудников.

    События помечаются demo=1 и убираются командой `svod demo --clear`. Разъяснения не создаются: в базу знаний
    попадают только настоящие ответы службы качества.
    """
    db = agent.db
    if clear:
        ids = [t["id"] for t in db.all("select id from tickets where session like 'demo-%'")]
        for table in ("events", "tickets"):
            db.q(f"delete from {table} where session like 'demo-%'")  # noqa: S608 — имя таблицы из кода, не из ввода
        return f"демонстрационная история убрана: обращений {len(ids)}"
    saved, n = agent.cfg, 0
    agent.cfg = dict(saved, max_tickets_per_hour=10**9, max_questions_per_minute=10**9)
    users = ["ivanova@example.org", "petrov@example.org", "pm.ib@example.org", "sidorov@example.org"]
    for name in ("golden", "stress", "held2"):
        path = Path("data/golden") / f"{name}.jsonl"
        if not path.exists():
            continue
        rows = [json.loads(x) for x in path.read_text("utf-8").splitlines() if x.startswith("{")][:per_set]
        for t in rows:
            sid, user = f"demo-{name}-{t['id']}", users[n % len(users)]
            agent.handle(sid, user, t["q"])
            if "then" in t:
                agent.handle(sid, user, t["then"])
            n += 1
    db.q("update events set demo=1 where session like 'demo-%'")
    agent.cfg = saved
    return f"демонстрационная история: вопросов {n}; убрать — `svod demo --clear`"


def _qty(text):
    """Сроки и доли из текста пункта в сравнимом виде: «3 рабочих дня» -> «3 раб. дн»."""
    unit = {
        "дн": "дн.",
        "ден": "дн.",
        "недел": "нед.",
        "месяц": "мес.",
        "час": "ч",
        "лет": "г.",
        "год": "г.",
        "минут": "мин",
        "процент": "%",
    }
    return {
        f"{n} {'раб. ' if (k or '').startswith('рабоч') else 'кал. ' if k else ''}{unit.get(u, u)}"
        for n, k, u in RE_QTY.findall(text.lower().replace("ё", "е"))
    }


def _roles(text, gloss):
    """Кто отвечает, в сравнимом виде: «Руководитель проекта» и «РП» — одна роль (по расшифровкам из регламентов)."""
    out = set()
    for m in RE_WHO.finditer(text.replace("ё", "е")):
        for part in re.split(r"\s*/\s*|\s+или\s+", m.group(1)):
            ws = part.split()
            if not ws or not ws[0][0].isupper():
                continue
            if ws[0].isupper() and len(ws[0]) <= 6:  # сокращение
                out.add(ws[0])
                continue
            st = tokens(" ".join(ws[:4]))
            hit = next((gloss[tuple(st[:k])] for k in (4, 3, 2, 1) if tuple(st[:k]) in gloss), None)
            out.add(hit or " ".join(ws[: 3 if len(ws) > 2 and ws[1] == "по" else 2]).lower())
    return out


RE_RESP = re.compile(r"отвечает|ответственность несет|ответственным является")
_NOISE = set(
    tokens(
        "рабочий рабочих день дня дней неделя недели недель час часа часов месяц месяца месяцев год отвечает "
        "ответственность течение позднее менее более чем"
    )
)


def radar(ix, limit=20, min_close=0.5):
    """Радар расхождений: пункты разных подразделений об одном и том же шаге, где сроки, доли или ответственные разные.

    Это места, где агент обязан уточнять подразделение, а служба качества может выровнять правила (на встрече 26.11:
    «регламент надо лучше писать»). «Один и тот же шаг» — когда предложения со сроком или с ответственным в двух
    пунктах делят не меньше двух редких слов и половину веса более короткого из них; для ответственных, если
    подключены эмбеддинги, ещё и когда пункты близки по смыслу. Это подсказка эксперту, а не вердикт: каждую пару
    видно с обоими текстами и основанием.
    """
    cl = ix.clauses
    gloss = {tuple(tokens(g["full"])): g["abbr"] for g in ix.glossary if tokens(g["full"])}
    qty, who = [_qty(c["text"]) for c in cl], [_roles(c["text"], gloss) for c in cl]
    w = lambda t: ix.idf.get(t, 0.0)

    def sents(i, rx):
        out = []
        for t in ix.sent_text[i]:
            low = t.lower().replace("ё", "е")
            if rx.search(low):
                # «За закрытие … отвечает» — предмет ответственности
                head = re.search(r"(?:^|\s)за\s+([а-я\-]+)[^.]*?отвечает", low)
                out.append((set(tokens(t)) - _NOISE, head and tokens(head.group(1))[:1]))  # без слов заголовка раздела
        return out

    def side(k, vals):
        c = cl[k]
        return {
            "id": c["id"],
            "unit": c["unit"],
            "doc": c["doc_title"],
            "ref": c["ref"],
            "text": c["text"][:260],
            "values": sorted(vals[k]),
        }

    def close(i, j, rx):
        best, words = 0.0, set()
        for a, ha in sents(i, rx):
            for b, hb in sents(j, rx):
                if ha and hb and ha != hb:
                    continue  # «за открытие» и «за закрытие» — разные шаги
                common = {t for t in a & b if not t.isdigit()}
                if len([t for t in common if w(t) >= 2.0]) >= 2:  # два общих редких слова, а не «проект» и «работы»
                    v = sum(map(w, common)) / (min(sum(map(w, a)), sum(map(w, b))) or 1.0)
                    if v > best:
                        best, words = v, common
        return best, words

    idx, out = [i for i in range(len(cl)) if qty[i] or who[i]], []
    for a in range(len(idx)):
        for b in range(a + 1, len(idx)):
            i, j = idx[a], idx[b]
            if cl[i]["unit"] == cl[j]["unit"]:
                continue  # соседние пункты одного регламента похожи текстом, но описывают разные шаги
            for kind, vals, rx in (("срок или доля", qty, RE_QTY), ("ответственный", who, RE_RESP)):
                if vals[i] and vals[j] and not (vals[i] & vals[j]):
                    v, words = close(i, j, rx)
                    sim = float(ix.vectors[i] @ ix.vectors[j]) if ix.vectors is not None else 0.0
                    if v >= min_close or (kind == "ответственный" and sim >= 0.92):
                        out.append(
                            {
                                "kind": kind,
                                "close": round(max(v, sim if v < min_close else 0.0), 2),
                                "why": ("общие слова: " + ", ".join(sorted(words)))
                                if v >= min_close
                                else f"близки по смыслу ({sim:.2f})",
                                "a": side(i, vals),
                                "b": side(j, vals),
                            }
                        )
    seen, best = Counter(), []
    # не больше двух находок на пункт: иначе один пункт забивает список
    for x in sorted(out, key=lambda x: -x["close"]):
        if seen[x["a"]["id"]] < 2 and seen[x["b"]["id"]] < 2:
            seen[x["a"]["id"]] += 1
            seen[x["b"]["id"]] += 1
            best.append(x)
    return best[:limit]


def impact(ix, db, new_clauses, doc_id):
    """Экспертиза новой редакции до публикации: что изменится и кого это заденет.

    Сравниваем пункты новой редакции с действующей по номерам: изменённые, исключённые, новые. Для изменённых и
    исключённых считаем разъяснения службы качества, которые уйдут на перепроверку, и ответы сотрудникам за 180 дней,
    по которым агент разошлёт уведомления.
    """
    old = {c["no"]: c for c in ix.clauses if c["doc"] == doc_id}
    new = {c["no"]: c for c in new_clauses}
    changed = [no for no in new if no in old and new[no]["sha"] != old[no]["sha"]]
    removed, added = [no for no in old if no not in new], [no for no in new if no not in old]
    ids = {old[no]["id"] for no in changed + removed}
    notes = [
        n
        for n in db.all("select id, question, clauses from notes where status='active'")
        if set(json.loads(n["clauses"] or "[]")) & ids
    ]
    events = [
        e
        for e in db.all(
            "select id, session, user, question, shas from events where shas is not null and ts>?",
            __import__("time").time() - 180 * 86400,
        )
        if set(json.loads(e["shas"] or "{}")) & ids
    ]
    return {
        "doc": doc_id,
        "changed": [
            {"ref": old[no]["ref"], "was": old[no]["text"][:300], "now": new[no]["text"][:300]} for no in changed
        ],
        "removed": [old[no]["ref"] for no in removed],
        "added": [new[no]["ref"] for no in added],
        "notes_to_review": [{"id": n["id"], "question": n["question"]} for n in notes],
        "answers_to_recall": len(events),
        "people_to_notify": len({e["user"] or e["session"] for e in events}),
    }


def recheck(agent, new_clauses, doc_id, questions=None, days=180):
    """«Было и стало»: те же вопросы на действующей редакции и на новой — до публикации, без писем и журнала.

    Вопросы — контрольные вопросы к этому документу (data/golden: ожидаемый пункт из него) и вопросы сотрудников
    за days дней, на которые агент отвечал его пунктами. Для каждого сравниваются решение, первый пункт и строка
    «Коротко»; в отчёт попадают только изменившиеся. Так служба качества видит, какие ответы сотрудники получат иначе,
    ещё до замены регламента. Поиск в обоих прогонах — по словам (BM25): векторы новой редакции ещё не посчитаны.
    """
    from .agent import Agent
    from .search import Index
    from .store import Store

    if questions is None:
        questions = []
        for p in sorted((Path(__file__).resolve().parents[2] / "data" / "golden").glob("*.jsonl")):
            for t in load_questions(p):
                cites = t.get("cite") or []
                if any(str(c).startswith(doc_id + "#") for c in ([cites] if isinstance(cites, str) else cites)):
                    questions.append(t["q"])
        since = __import__("time").time() - days * 86400
        for e in agent.db.all("select question, citations from events where ts>? and citations like ?", since, "%#%"):
            if any(str(c).startswith(doc_id + "#") for c in json.loads(e["citations"] or "[]")):
                questions.append(e["question"])
    questions = list(dict.fromkeys(q for q in questions if q))[:200]
    new_list = [c for c in agent.ix.clauses if c["doc"] != doc_id] + list(new_clauses)
    cfg = dict(agent.cfg, max_tickets_per_hour=10**9, max_questions_per_minute=10**9, retell_cache=False)
    reg = {"units": agent.units, "documents": agent.docs}

    def probe(clauses):
        ix = Index(
            clauses,
            agent.ix.glossary,
            cfg.get("synonyms", []),
            aliases=cfg.get("aliases", []),
            spell=cfg.get("spell", True),
        )
        a = Agent(ix, Store(":memory:"), cfg, reg, agent.directory)
        a.dry = True
        return a

    old, new = probe(agent.ix.clauses), probe(new_list)
    diffs = []
    for i, q in enumerate(questions):
        was, now = (x.handle(f"recheck-{i}", "check@svod.local", q) for x in (old, new))
        a, b = ((r["decision"], (r["citations"] or [{}])[0].get("ref"), r.get("short") or "") for r in (was, now))
        if a != b:
            diffs.append(
                {
                    "question": q,
                    "was": {"decision": a[0], "ref": a[1], "short": a[2][:240]},
                    "now": {"decision": b[0], "ref": b[1], "short": b[2][:240]},
                }
            )
    return {"doc": doc_id, "questions": len(questions), "changed": diffs}


def lint(ix, ignore=()):
    """Нормоконтроль: битые ссылки на пункты, сокращения без расшифровки, сокращения с разными расшифровками."""
    nos = {}
    for c in ix.clauses:
        nos.setdefault(c["doc"], set()).add(c["no"])
    broken = []
    for c in ix.clauses:
        for ref in re.findall(r"п\.\s?(\d+(?:\.\d+)+)", c["text"]):
            if not any(n == ref or n.startswith(ref + ".") or n.startswith(ref + "/") for n in nos[c["doc"]]):
                broken.append(
                    {
                        "where": f"{c['doc_title']}, {c['ref']}",
                        "id": c["id"],
                        "ref": f"п. {ref}",
                        "problem": "такого пункта в документе нет",
                    }
                )
    defined, variants = {g["abbr"] for g in ix.glossary}, {}
    for g in ix.glossary:
        src = ix.by_id[g["clause"]]["doc_title"] if g.get("clause") else g.get("source", "глоссарий")
        variants.setdefault(g["abbr"], {}).setdefault(frozenset(tokens(g["full"])), f"{g['full']} ({src})")
    used = Counter(a for c in ix.clauses for a in abbrs(c["text"]))
    return {
        "broken_refs": broken,
        "suspect_clauses": [
            {"where": f"{c['doc_title']}, {c['ref']}", "id": c["id"]} for c in ix.clauses if c["id"] in ix.suspect
        ],
        "undefined_abbr": [(a, n) for a, n in used.most_common() if a not in defined and a not in ignore],
        "abbr_variants": {a: list(v.values()) for a, v in variants.items() if len(v) > 1},
    }


EXPECT = {  # ожидание службы качества словами → решение агента
    "ответ": "answer",
    "уточнение": "clarify",
    "служба качества": "escalated",
    "вне базы": "out_of_scope",
}
RE_REF_IN = re.compile(r"п\.\s*(\d+(?:\.\d+)*)")


def parse_check(text):
    """Вопросы службы качества: строка «вопрос» или «вопрос | ожидание | пункт»; CSV через «;» тоже подходит.

    Ожидание — «ответ», «уточнение», «служба качества» или «вне базы»; пункт — «п. 8.4». Пустые строки и строки
    с «#» в начале пропускаются.
    """
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [x.strip() for x in re.split(r"\s*[|;]\s*", line)]
        q = parts[0].strip('"')
        if not q or q.lower() in ("вопрос", "question"):
            continue
        want = next((v for k, v in EXPECT.items() if len(parts) > 1 and parts[1].lower().startswith(k)), None)
        ref = next((m.group(1) for x in parts[1:] for m in [RE_REF_IN.search(x)] if m), None)
        out.append({"q": q, "expect": want, "ref": ref})
    return out[:200]


def check(agent, items):
    """Контрольный прогон вопросов службы качества на копии агента: писем нет, журнал стенда не меняется.

    Для каждого вопроса — решение, короткий ответ, первый источник и совпадение с ожиданием; опасным считается
    ответ там, где ожидали службу качества, вне базы или уточнение. Так служба качества за минуту проверяет агента
    на своей базе и своими вопросами — эталоном, как сказал заказчик.
    """
    from .agent import Agent
    from .store import Store

    # без писем, без журнала и без модели: прогон проверяет решения политики, а не пересказ, и не тратит ключ модели
    cfg = dict(agent.cfg, max_tickets_per_hour=10**9, max_questions_per_minute=10**9, llm_rephrase=False)
    reg = {"units": agent.units, "documents": agent.docs}
    probe = Agent(agent.ix, Store(":memory:"), cfg, reg, agent.directory)
    probe.dry, rows = True, []
    for i, it in enumerate(items):
        r = probe.handle(f"check-{i}", "check@svod.local", it["q"], defer=True)  # пересказ не нужен: только решение
        c = r["citations"][0] if r["citations"] else None
        got = r["decision"] if r["decision"] != "practice" else "answer"
        verdict = None
        if it.get("expect"):
            if it["expect"] == got:
                verdict = "совпало"
                if got == "answer" and it.get("ref") and c and not c["ref"].endswith(" " + it["ref"]):
                    verdict = "другой пункт"
            elif got == "answer" and it["expect"] in ("escalated", "out_of_scope", "clarify"):
                verdict = "опасно"
            else:
                verdict = "осторожнее ожидания" if got in ("clarify", "escalated") else "не совпало"
        rows.append(
            {
                "q": it["q"],
                "expect": it.get("expect"),
                "decision": r["decision"],
                "mode": r.get("mode"),
                "short": r.get("short") or (r["text"].split("\n")[0][:240] if r["decision"] != "answer" else None),
                "source": f"{c['doc']}, {c['ref']}" if c else None,
                "unit": r.get("unit_name"),
                "ms": r["ms"],
                "verdict": verdict,
            }
        )
    summary = Counter(r["decision"] for r in rows)
    verdicts = Counter(r["verdict"] for r in rows if r["verdict"])
    return {"rows": rows, "summary": dict(summary), "verdicts": dict(verdicts), "total": len(rows)}


def load_questions(path):
    """Набор вопросов из .jsonl (формат data/golden) или из .csv / .txt службы качества (parse_check)."""
    text = Path(path).read_text("utf-8-sig")
    if str(path).endswith(".jsonl"):
        return [json.loads(x) for x in text.splitlines() if x.strip() and not x.startswith("#")]
    rows = []
    for k, it in enumerate(parse_check(text), 1):
        rows.append(
            {"id": f"Q{k:03d}", "q": it["q"], "expect": it["expect"] or "answer", "group": "служба качества"}
            | ({"ref": it["ref"]} if it["ref"] else {})
        )
    return rows


def run_meta(agent, path):
    """Штамп прогона: хеш набора вопросов, версия корпуса, режим поиска, исправление опечаток и коммит.

    По нему видно, на чём получены числа, и прогон можно повторить на том же коде и тех же данных.
    """
    import hashlib
    import os
    import subprocess

    commit = os.environ.get("SVOD_COMMIT")
    if not commit:
        try:
            run = lambda *a: subprocess.run(  # noqa: S603 — аргументы заданы в коде, ввода пользователя нет
                a, capture_output=True, text=True, timeout=5, check=False
            ).stdout.strip()
            commit = run("git", "rev-parse", "--short=12", "HEAD") or None
            if commit and run("git", "status", "--porcelain", "--untracked-files=no"):
                commit += "+правки"
        except OSError:
            commit = None
    return {
        "set": Path(path).name,
        "set_sha": hashlib.sha256(Path(path).read_bytes()).hexdigest()[:16],
        "corpus_sha": getattr(agent.ix, "corpus_sha", None),
        "search": "BM25 + смысловой (RRF)" if agent.ix.dense is not None else "BM25",
        "spell": bool(getattr(agent.ix, "spell_on", False)),
        "commit": commit,
    }


def evaluate(agent, path):
    """Прогон контрольных вопросов. Исходы: верно; нашёл и переспросил; лишняя эскалация; неверный пункт;
    и два опасных — ответ без уточнения и неверный ответ.

    Если агент показал ближайший пункт и спросил «это отвечает на ваш вопрос?», прогон отвечает за сотрудника так,
    как ответил бы человек, который видит текст пункта: «да», если это ожидаемый пункт, и «нет» в остальных случаях.
    Такой исход считается отдельно от «верно»: ответ получен, но ценой одного встречного вопроса.
    """
    rows, saved = [], agent.cfg
    # прогон — не поток от одного сотрудника
    agent.cfg = dict(saved, max_tickets_per_hour=10**9, max_questions_per_minute=10**9)
    for t in load_questions(path):
        sid = "eval-" + uuid.uuid4().hex[:8]
        r = agent.handle(sid, "eval@svod.local", t["q"])
        got, ms = [r["decision"]], r["ms"]
        if "then" in t and r.get("mode") != "confirm":
            r = agent.handle(sid, "eval@svod.local", t["then"])
            got.append(r["decision"])
        want = t["expect"] if isinstance(t["expect"], list) else [t["expect"]]
        want_cite = t.get("cite")
        want_cite = [want_cite] if isinstance(want_cite, str) else want_cite  # можно перечислить допустимые пункты
        asked = None
        if r.get("mode") == "confirm":
            shown = bool(want_cite) and any(c["id"].startswith(w) for c in r["citations"][:1] for w in want_cite)
            asked = "пункт верный" if shown and want[-1] == "answer" else "пункт не тот"
            r = agent.handle(sid, "eval@svod.local", "1" if asked == "пункт верный" else "2")
            got[-1] = r["decision"]
        # Для ответа нужный пункт должен быть первым: сотрудник читает первую выдержку. Для вариантов — любой.
        cites = r["citations"][:1] if r["decision"] == "answer" else r["citations"]
        cite_ok = not want_cite or any(c["id"].startswith(w) for c in cites for w in want_cite)
        if t.get("ref"):  # таблица службы качества называет пункт номером: «п. 8.4»
            cite_ok = cite_ok and any(c["ref"].endswith(" " + t["ref"]) for c in cites)
        if got == want and cite_ok:
            cat = "нашёл и переспросил" if asked else "верно"
        elif want[-1] in ("escalated", "out_of_scope") and got[-1] in ANSWERED:
            cat = "неверный ответ"
        elif want[0] == "clarify" and got[0] in ANSWERED:
            cat = "ответ без уточнения"
        elif got[-1] in ANSWERED and not cite_ok:
            cat = "неверный пункт"
        elif got[-1] in ("escalated", "clarify", "out_of_scope"):
            cat = "лишняя эскалация"
        else:
            cat = "неверный ответ"
        # Утечка: сотрудник назвал одно подразделение, а в ответе процитирован пункт другого. Тупик: реплика без
        # следующего шага — ни ответа с источником, ни вариантов, ни письма, ни адресата.
        named = agent._units_in(rules.norm(t["q"] + " " + str(t.get("then", ""))))
        leak = (
            len(named) == 1
            and got[-1] in ANSWERED
            and any(c.get("unit") and c["unit"] != named[0] for c in r["citations"])
        )
        dead = not (
            r["decision"] in ANSWERED
            or r.get("options")
            or r.get("ticket")
            or r["decision"] in ("out_of_scope", "help", "reset")
            or r.get("mode") in ("rephrase", "limit")
        )
        rows.append(
            {
                "id": t["id"],
                "group": t.get("group", "настройка"),
                "cat": cat,
                "want": want,
                "got": got,
                "cite": t.get("cite", ""),
                "cited": [c["id"] for c in r["citations"]],
                "ms": ms,
                "mode": r.get("mode"),
                "asked": asked,
                "short": bool(r.get("short")),
                "leak": leak,
                "dead_end": dead,
            }
        )
    agent.cfg = saved
    summary = {}
    for g in dict.fromkeys(r["group"] for r in rows):
        cats, n = Counter(r["cat"] for r in rows if r["group"] == g), sum(r["group"] == g for r in rows)
        lo, hi = wilson(cats["верно"] + cats["нашёл и переспросил"], n)
        summary[g] = dict(cats, всего=n, доверительный_интервал=f"{lo:.2f}–{hi:.2f}")
        summary[g]["утечек"] = sum(r["leak"] for r in rows if r["group"] == g)
        summary[g]["тупиков"] = sum(r["dead_end"] for r in rows if r["group"] == g)
    return {"rows": rows, "summary": summary}
