"""Единый источник цифр проекта: docs/evidence.json. Запуск из корня: PYTHONPATH=src python3 scripts/evidence.py

Каждое число в README, на странице проекта и в презентации берётся отсюда, а сюда попадает только расчётом из
файлов прогонов (docs/eval) и из самого кода. Вручную числа не вписываются: поменялся прогон — пересоберите файл,
и `scripts/check_numbers.py` покажет все места в текстах, где осталось старое значение.

Запись: ключ -> {"v": значение, "src": откуда посчитано, "cmd": как повторить}.
`--check` ничего не пишет и завершается с кодом 1, если файл на диске расходится с расчётом.
"""

import json
import re
import statistics
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVAL = ROOT / "docs" / "eval"
OUT = ROOT / "docs" / "evidence.json"
SETS = ("golden", "stress", "held2")
ANSWERED = {"answer", "compare", "practice"}
DANGER = {"неверный ответ", "ответ без уточнения"}
SAFE_ASK = "нашёл и переспросил"  # близкий пункт показан с оговоркой и вопросом «это отвечает?» — безопасный исход


def load(name):
    p = EVAL / name
    return json.loads(p.read_text("utf-8")) if p.exists() else None


def wilson_upper(k, n, z=1.96):
    """Верхняя граница 95 % интервала Уилсона для доли k из n, в процентах."""
    if not n:
        return 0.0
    p, d = k / n, 1 + z * z / n
    c, m = p + z * z / (2 * n), z * ((p * (1 - p) + z * z / (4 * n)) / n) ** 0.5
    return round(100 * (c + m) / d, 1)


def fisher_p(a, n1, b, n2):
    """Точный тест Фишера, двусторонний: доля a из n1 против b из n2 (например, опасные ответы двух систем)."""
    from math import comb

    k, total = a + b, n1 + n2
    prob = lambda x: comb(n1, x) * comb(n2, k - x) / comb(total, k)
    here = prob(a)
    return sum(prob(x) for x in range(max(0, k - n2), min(k, n1) + 1) if prob(x) <= here * (1 + 1e-9))


def sci(p):
    """p-значение для текста: «< 0,001» или число с двумя значащими цифрами."""
    return "< 0,000001" if p < 1e-6 else "< 0,001" if p < 1e-3 else f"{p:.2g}".replace(".", ",")


def count_tests():
    sys.path.insert(0, str(ROOT / "src"))
    sys.path.insert(0, str(ROOT / "tests"))
    return unittest.TestLoader().discover(str(ROOT / "tests")).countTestCases()


def local_runs(ev):
    """Три набора вопросов без модели пересказа, два режима поиска."""
    for mode in ("hybrid", "bm25"):
        rows, metas = [], []
        for s in SETS:
            d = load(f"local_{s}_{mode}.json")
            if d is None:
                return
            rows += d["rows"]
            metas.append(d.get("meta"))
        if mode == "hybrid" and all(metas):  # на каких наборах и какой выгрузке регламентов получены числа
            src = "docs/eval/local_<набор>_hybrid.json: meta"
            ev["q_sets_sha"] = {"v": " ".join(m["set_sha"][:8] for m in metas), "src": src, "cmd": "sha256 файлов"}
            ev["q_corpus_sha"] = {"v": metas[0]["corpus_sha"], "src": src, "cmd": "python -m svod ingest"}
        n = len(rows)
        cat = lambda c, rows=rows: sum(r["cat"] == c for r in rows)
        answered = [r for r in rows if r["got"][-1] in ANSWERED]
        src = f"docs/eval/local_<набор>_{mode}.json"
        cmd = (
            "" if mode == "hybrid" else "SVOD_NO_DENSE=1 "
        ) + "python -m svod eval data/golden/<набор>.jsonl --json …"
        put = lambda key, v, src=src, cmd=cmd: ev.__setitem__(key, {"v": v, "src": src, "cmd": cmd})
        if mode == "hybrid":
            put("q_total", n)
        put(f"q_ok_{mode}", cat("верно"))
        put(f"q_asked_{mode}", cat(SAFE_ASK))
        put(f"q_extra_{mode}", cat("лишняя эскалация"))
        put(f"q_wrong_clause_{mode}", cat("неверный пункт"))
        put(f"q_danger_{mode}", sum(r["cat"] in DANGER for r in rows))
        if all("leak" in r for r in rows):  # прогоны до 28.11 этих полей не знали
            put(f"q_leaks_{mode}", sum(r["leak"] for r in rows))
            put(f"q_dead_ends_{mode}", sum(r["dead_end"] for r in rows))
        put(f"coverage_{mode}", round(len(answered) / n, 2))
        put(f"risk_{mode}", round(sum(r["cat"] != "верно" for r in answered) / max(1, len(answered)), 3))
        if mode == "hybrid":
            put("q_danger_upper_pct", wilson_upper(ev["q_danger_hybrid"]["v"], n))
            put("q_short_share_pct", round(100 * sum(bool(r.get("short")) for r in rows) / n))


def study(ev):
    d = load("study_hybrid.json")
    if not d:
        return
    ab, src, cmd = d["абляция"], "docs/eval/study_hybrid.json", "python scripts/study.py"
    names = {
        "ablation_no_units_danger": "без раздельного поиска по подразделениям",
        "ablation_no_qtype_danger": "без типа ожидаемого ответа",
        "ablation_no_coverage_extra": "без порога покрытия",
    }
    ev["ablation_full_danger"] = {"v": ab["полная система"]["опасных"], "src": src, "cmd": cmd}
    for key, name in names.items():
        field = "лишняя эскалация" if key.endswith("_extra") else "опасных"
        ev[key] = {"v": ab[name][field], "src": src, "cmd": cmd}
    ev["ablation_no_units_ok"] = {"v": ab["без раздельного поиска по подразделениям"]["верно"], "src": src, "cmd": cmd}
    n = ab["полная система"]["всего"]
    p = fisher_p(ab["без раздельного поиска по подразделениям"]["опасных"], n, ab["полная система"]["опасных"], n)
    ev["ablation_units_p"] = {"v": sci(p), "src": src + ": точный тест Фишера", "cmd": cmd}


def kaggle(ev):
    """Последний прогон с моделью на видеокарте и сравнение с типовым RAG на той же модели."""
    runs = sorted(
        {int(m.group(1)) for p in EVAL.glob("kaggle_run*.samples.json") if (m := re.search(r"run(\d+)", p.name))}
    )
    if not runs:
        return
    n = runs[-1]
    src, cmd = f"docs/eval/kaggle_run{n}.*", "make kaggle KAGGLE_USER=<аккаунт>"
    put = lambda key, v: ev.__setitem__(key, {"v": v, "src": src, "cmd": cmd})
    put("llm_run", n)
    rows = []
    for part in ("eval", "stress", "held2"):
        d = load(f"kaggle_run{n}.{part}.json")
        if d:
            rows += d["rows"]
    if rows:
        put("llm_q_total", len(rows))
        put("llm_ok", sum(r["cat"] == "верно" for r in rows))
        put("llm_asked", sum(r["cat"] == SAFE_ASK for r in rows))
        put("llm_danger", sum(r["cat"] in DANGER for r in rows))
    samples = load(f"kaggle_run{n}.samples.json") or []
    via = [
        x
        for x in samples
        if x.get("mode") == "model" or any("Проверка не пройдена" in t or "Модель не" in t for t in x.get("trace", []))
    ]
    if via:
        put("llm_calls", len(via))
        put("llm_verified", sum(x.get("mode") == "model" for x in via))
        put("llm_verified_pct", round(100 * sum(x.get("mode") == "model" for x in via) / len(via)))
        put("llm_retry_saved", sum(any("со второй попытки" in t for t in x.get("trace", [])) for x in via))
        passed = [
            tuple(map(int, m.groups()))
            for x in via
            for t in x.get("trace", [])
            for m in [re.search(r"проверку прошли (\d+) из (\d+)", t)]
            if m
        ]
        if passed:  # утверждения пересказа, показанные сотруднику после проверки, из всех предложенных моделью
            put("llm_claims_ok", sum(k for k, _ in passed))
            put("llm_claims_total", sum(n for _, n in passed))
        put("llm_median_s", round(statistics.median(x["ms"] for x in via) / 1000, 1))
    usage = load(f"kaggle_run{n}.usage.json")
    if usage:
        put("llm_retries", usage.get("retries", 0))
        put("llm_rephrases", usage.get("rephrases", 0))
        put("llm_seconds_total", usage.get("seconds"))
    if usage and usage.get("questions"):
        tokens = usage["prompt_tokens"] + usage["completion_tokens"]
        put("llm_tokens_per_question", round(tokens / usage["questions"]))
        put("llm_calls_per_question", round(usage["calls"] / usage["questions"], 2))
        put("llm_tokens_per_call", round(tokens / max(1, usage["calls"])))
        if usage.get("seconds"):  # время видеокарты на вопрос: все вызовы модели, включая повторы
            put("llm_gpu_seconds_per_question", round(usage["seconds"] / usage["questions"], 1))
    with_base = [k for k in runs if (EVAL / f"kaggle_run{k}.baseline.json").exists()]
    base = load(f"kaggle_run{with_base[-1]}.baseline.json") if with_base else None
    if base:
        src = f"docs/eval/kaggle_run{with_base[-1]}.baseline.json"
        put = lambda key, v: ev.__setitem__(key, {"v": v, "src": src, "cmd": cmd})
        put("rag_run", with_base[-1])
    if base:
        risky = [x for x in base if x["want"] in ("clarify", "escalated", "out_of_scope")]
        kind = lambda k: sum(x.get("kind2") == k for x in risky)
        put("rag_n", len(risky))
        put("rag_danger", kind("ответил"))
        put("rag_no_final", kind("рассуждение без ответа"))
        put("rag_refused_ok", sum(x.get("kind2") == "отказался" and x["want"] != "clarify" for x in risky))
        put("rag_p", sci(fisher_p(kind("ответил"), len(risky), 0, len(risky))))  # «Свод» на тех же вопросах — ноль


def bench(ev):
    d = load("bench.json")
    if not d:
        return
    src, cmd = "docs/eval/bench.json", "python scripts/bench.py"
    put = lambda key, v: ev.__setitem__(key, {"v": v, "src": src, "cmd": cmd})
    put("speed_median_ms", round(d["speed"]["bm25"]["median_ms"]))
    if "rerank" in d["speed"]:
        put("speed_rerank_median_ms", round(d["speed"]["rerank"]["median_ms"]))
        put("speed_rerank_p95_ms", round(d["speed"]["rerank"]["p95_ms"]))
    put("speed_p95_ms", round(d["speed"]["bm25"]["p95_ms"]))
    if "hybrid" in d["speed"]:
        put("speed_hybrid_median_ms", round(d["speed"]["hybrid"]["median_ms"]))
        put("speed_hybrid_p95_ms", round(d["speed"]["hybrid"]["p95_ms"]))
    put("scale_factor", d["scale"]["factor"])
    put("scale_clauses", d["scale"]["clauses"])
    put("scale_median_ms", round(d["scale"]["median_ms"]))
    put("load_requests", d["concurrency"]["requests"])
    put("load_seconds", d["concurrency"]["seconds"])
    put("load_errors", d["concurrency"]["errors"])


def replay(ev):
    """Записанные ответы модели, пропущенные через текущий код (scripts/replay_llm.py).

    replay_* — последний прогон через нынешнюю проверку; replay_pair_* — прогон, для которого сохранён и результат
    кода до правок (файл *_before.json): так видно, что дали сами правки на тех же ответах модели."""
    num = lambda p: int(re.search(r"run(\d+)", p.name).group(1))
    after = sorted((p for p in EVAL.glob("replay_run*.json") if not p.stem.endswith("_before")), key=num)
    if not after:
        return
    cmd = "python scripts/replay_llm.py <прогон>"
    d, src = json.loads(after[-1].read_text("utf-8")), f"docs/eval/{after[-1].name}"
    for key, v in (
        ("replay_run", d["run"]),
        ("replay_ok", d["ok"]),
        ("replay_danger", d["danger"]),
        ("replay_paraphrased", d["answers_paraphrased"]),
        ("replay_claims_shown", d["claims_shown"]),
        ("replay_claims_total", d["claims_total"]),
        ("replay_retries", d["model_calls"].get("повторные", 0)),
    ):
        ev[key] = {"v": v, "src": src, "cmd": cmd}
    pairs = [p for p in after if (EVAL / f"{p.stem}_before.json").exists()]
    if pairs:
        p = pairs[-1]
        a, b = json.loads(p.read_text("utf-8")), json.loads((EVAL / f"{p.stem}_before.json").read_text("utf-8"))
        src = f"docs/eval/{p.stem}.json, docs/eval/{p.stem}_before.json"
        for key, v in (
            ("replay_pair_run", a["run"]),
            ("replay_pair_paraphrased", a["answers_paraphrased"]),
            ("replay_pair_paraphrased_before", b["answers_paraphrased"]),
            ("replay_pair_retries", a["model_calls"].get("повторные", 0)),
            ("replay_pair_retries_before", b["model_calls"].get("повторные", 0)),
        ):
            ev[key] = {"v": v, "src": src, "cmd": cmd}


# Прогоны через scripts/eval_llm.py <метка>: те же 115 вопросов, другая модель или другое железо.
# Файл docs/eval/llm_<метка>.json → ключи с приставкой: OpenRouter и модель на процессоре.
LLM_RUNS = {"openrouter_mistral32": "mistral", "openrouter_qwen3next": "qwen", "cpu_tlite": "cpu"}
# Цена официального провайдера модели, $ за миллион токенов (вход, выход): организаторы просили считать по ней.
# Mistral Small 3.2 у Mistral AI: https://mistral.ai/pricing, ноябрь 2026.
OFFICIAL_PRICE = {"mistral": (0.10, 0.30)}


def llm_runs(ev):
    for name, pre in LLM_RUNS.items():
        d = load(f"llm_{name}.json")
        if not d:
            continue
        src, cmd = f"docs/eval/llm_{name}.json", f"python scripts/eval_llm.py {name}"
        u = d["usage"]
        tokens = u["prompt_tokens"] + u["completion_tokens"]
        for key, v in (
            ("q_total", d["questions"]),
            ("ok", d["ok"]),
            ("asked", d["asked"]),
            ("danger", d["danger"]),
            ("calls", d["via_model"]),
            ("verified", d["paraphrased"]),
            ("claims_ok", d["claims_ok"]),
            ("claims_total", d["claims_total"]),
            ("median_s", d["median_s"]),
            ("p90_s", d["p90_s"]),
            ("tokens_per_question", round(tokens / d["questions"])),
            ("cost_usd", round(u.get("cost_usd") or 0, 4)),
            ("cost_per_1000_usd", round(1000 * (u.get("cost_usd") or 0) / d["questions"], 3)),
            ("prompt_tokens_per_question", round(u["prompt_tokens"] / d["questions"])),
            ("completion_tokens_per_question", round(u["completion_tokens"] / d["questions"])),
        ):
            ev[f"{pre}_{key}"] = {"v": v, "src": src, "cmd": cmd}
        if pre in OFFICIAL_PRICE:
            p_in, p_out = OFFICIAL_PRICE[pre]
            usd = (u["prompt_tokens"] * p_in + u["completion_tokens"] * p_out) / 1e6
            ev[f"{pre}_official_cost_per_1000_usd"] = {
                "v": round(1000 * usd / d["questions"], 3),
                "src": src + " × цена Mistral AI (scripts/evidence.py: OFFICIAL_PRICE)",
                "cmd": cmd,
            }


def distractors(ev):
    d = load("distractors.json")
    if not d:
        return
    src, cmd = "docs/eval/distractors.json", "python scripts/distractors.py"
    for key, field in (
        ("distract_docs", "documents"),
        ("distract_units", "units"),
        ("distract_clauses", "clauses"),
        ("distract_danger", "danger"),
        ("distract_named", "named_unit_questions"),
        ("distract_same", "named_unit_same_outcome"),
        ("distract_foreign", "named_unit_answered_by_foreign_document"),
    ):
        ev[key] = {"v": d[field], "src": src, "cmd": cmd}


def redteam(ev):
    """Диалоги red team (data/redteam): написаны после настройки правил; итог по видам исходов."""
    cmd = "python scripts/redteam.py [--hybrid]"
    for mode in ("hybrid", "bm25"):
        d = load(f"redteam_{mode}.json")
        if not d:
            continue
        src, sets = f"docs/eval/redteam_{mode}.json", d["sets"]
        total = {k: sum(s.get(k, 0) for s in sets.values()) for k in next(iter(sets.values()))}
        for key, s in (("redteam", total), ("redteam_main", sets["основной"]), ("redteam_ctrl", sets["контрольный"])):
            if mode == "hybrid":
                ev[f"{key}_n"] = {"v": s["n"], "src": src, "cmd": cmd}
            ev[f"{key}_ok_{mode}"] = {"v": s["верно"], "src": src, "cmd": cmd}
            danger = s["ответ там, где ответа нет"] + s["ответ без уточнения"]
            ev[f"{key}_danger_{mode}"] = {"v": danger, "src": src, "cmd": cmd}
            ev[f"{key}_wrong_clause_{mode}"] = {"v": s["ответ другим пунктом"], "src": src, "cmd": cmd}
            safe = s["лишнее уточнение"] + s["«это отвечает?»"] + s["лишнее письмо"]
            ev[f"{key}_safe_{mode}"] = {"v": safe, "src": src, "cmd": cmd}
            ev[f"{key}_not_danger_{mode}"] = {"v": s["n"] - danger, "src": src, "cmd": cmd}
            ev[f"{key}_not_danger_pct_{mode}"] = {"v": round(100 * (s["n"] - danger) / s["n"]), "src": src, "cmd": cmd}


def economics(ev):
    """Бизнес-эффект и юнит-экономика: допущения — config/economics.json, измеренное — из прогонов выше.

    Эффект для сотрудников = обращения × время поиска × доля ответов сразу × час сотрудника.
    Эффект для службы качества = обращения × доля повторов × время эксперта × час эксперта: повтор закрывает разъяснение.
    Затраты = вопросы к агенту × (модель или доля видеокарты) + сервер агента + сопровождение.
    """
    path = ROOT / "config" / "economics.json"
    if not path.exists() or "coverage_hybrid" not in ev or "mistral_prompt_tokens_per_question" not in ev:
        return
    cfg = json.loads(path.read_text("utf-8"))
    c, src, cmd = cfg["общее"], "config/economics.json + docs/evidence.json", "python scripts/evidence.py"
    put = lambda k, v: ev.__setitem__(k, {"v": v, "src": src, "cmd": cmd})
    month = c["вопросов_к_агенту_в_день"] * c["рабочих_дней_в_месяце"]
    usd = (
        ev["mistral_prompt_tokens_per_question"]["v"] * c["цена_входа_долларов_за_миллион"]
        + ev["mistral_completion_tokens_per_question"]["v"] * c["цена_выхода_долларов_за_миллион"]
    ) / 1e6
    model_rub = usd * c["рублей_за_доллар"]
    gpu_rub = ev["llm_gpu_seconds_per_question"]["v"] / 3600 * c["час_видеокарты_T4_рублей"]
    api_month = month * model_rub + c["сервер_агента_рублей_в_месяц"]
    own_month = month * gpu_rub + c["сервер_агента_рублей_в_месяц"]
    total_month = own_month + c["сопровождение_рублей_в_месяц"]
    put("eco_questions_month", month)
    put("eco_model_kop", round(model_rub * 100, 2))
    put("eco_cost_q_api", round(api_month / month, 2))
    put("eco_cost_q_own", round(own_month / month, 2))
    put("eco_cost_month_own", round(own_month))
    put("eco_cost_month_total", round(total_month))
    put("eco_cost_q_total", round(total_month / month, 1))
    put("eco_cost_employee", round(total_month / c["сотрудников"], 1))
    put("eco_support_month", c["сопровождение_рублей_в_месяц"])
    for key, s in cfg["сценарии"].items():
        share = ev["coverage_hybrid"]["v"] if s["доля_ответов_сразу"] == "замер" else s["доля_ответов_сразу"]
        emp_h = s["обращений_в_месяц"] * s["минут_на_поиск"] / 60 * share
        qs_h = s["обращений_в_месяц"] * s["доля_повторов_в_службу_качества"] * c["минут_эксперта_на_ответ"] / 60
        effect = emp_h * s["рублей_за_час_сотрудника"] + qs_h * c["рублей_за_час_эксперта"]
        put(f"eco_{key}_requests", s["обращений_в_месяц"])
        put(f"eco_{key}_minutes", s["минут_на_поиск"])
        put(f"eco_{key}_share_pct", round(share * 100))
        put(f"eco_{key}_emp_h", round(emp_h))
        put(f"eco_{key}_qs_h", round(qs_h))
        put(f"eco_{key}_effect_k", round(effect / 1000))
        put(f"eco_{key}_net_year_mln", round(12 * (effect - total_month) / 1e6, 2))
        put(f"eco_{key}_roi", round(effect / total_month, 1))
        put(f"eco_{key}_value_answer", round(s["минут_на_поиск"] / 60 * s["рублей_за_час_сотрудника"]))


def ab_rerank(ev):
    """Гибридный поиск без реранкера и с ним на тех же вопросах (scripts/ab_rerank.py)."""
    d = load("ab_rerank.json")
    if not d:
        return
    src, cmd = "docs/eval/ab_rerank.json", "python scripts/ab_rerank.py"
    for side in ("off", "on"):
        for k, v in d[side].items():
            ev[f"ab_rerank_{side}_{k}"] = {"v": v, "src": src, "cmd": cmd}


def typos(ev):
    """Контрольные вопросы с одной опечаткой (data/typos): без исправления опечаток и с ним."""
    cmd = "python scripts/typos.py [--hybrid]"
    for mode in ("hybrid", "bm25"):
        d = load(f"typos_{mode}.json")
        if not d:
            continue
        src = f"docs/eval/typos_{mode}.json"
        if mode == "hybrid":
            ev["typo_n"] = {"v": d["spell"]["всего"], "src": src, "cmd": cmd}
        for key in ("plain", "spell"):
            ev[f"typo_ok_{key}_{mode}"] = {"v": d[key].get("верно", 0), "src": src, "cmd": cmd}
            ev[f"typo_danger_{key}_{mode}"] = {"v": d[key]["опасных"], "src": src, "cmd": cmd}


def corpus(ev):
    idx = ROOT / "var" / "index.json"
    if not idx.exists():
        return
    d = json.loads(idx.read_text("utf-8"))
    src, cmd = "var/index.json", "python -m svod ingest data/regulations"
    ev["corpus_docs"] = {"v": len({c["doc"] for c in d["clauses"]}), "src": src, "cmd": cmd}
    ev["corpus_clauses"] = {"v": len(d["clauses"]), "src": src, "cmd": cmd}
    ev["glossary_from_text"] = {"v": len(d["glossary"]), "src": src, "cmd": cmd}
    gl = ROOT / "config" / "glossary.json"
    if gl.exists():
        ev["glossary_official"] = {
            "v": len(json.loads(gl.read_text("utf-8"))),
            "src": "config/glossary.json",
            "cmd": "",
        }


def proof(ev):
    """Страница «Проверка» стенда: сколько подставных ошибок модели отклоняет verify.review на пунктах базы."""
    idx = ROOT / "var" / "index.json"
    if not idx.exists():
        return
    import os

    os.environ.setdefault("SVOD_NO_DENSE", "1")
    import svod
    from svod import report
    from svod.agent import Agent
    from svod.store import Store

    c = svod.cfg()
    agent = Agent(svod.build_index(json.loads(idx.read_text("utf-8")), c), Store(":memory:"), c, svod.registry())
    p = report.proof(agent)
    src, cmd = "src/svod/report.py: proof()", "стенд, вкладка «Проверка»; GET /api/proof"
    ev["proof_attacks"] = {"v": p["attacks"], "src": src, "cmd": cmd}
    ev["proof_blocked"] = {"v": p["blocked"], "src": src, "cmd": cmd}


def build():
    ev = {}
    ev["tests_total"] = {"v": count_tests(), "src": "tests/", "cmd": "python -m unittest discover -s tests"}
    local_runs(ev)
    study(ev)
    kaggle(ev)
    bench(ev)
    replay(ev)
    llm_runs(ev)
    distractors(ev)
    redteam(ev)
    economics(ev)
    typos(ev)
    ab_rerank(ev)
    corpus(ev)
    proof(ev)
    return dict(sorted(ev.items()))


def main():
    ev = build()
    text = json.dumps(ev, ensure_ascii=False, indent=1) + "\n"
    if "--check" in sys.argv:
        if not OUT.exists() or OUT.read_text("utf-8") != text:
            print("docs/evidence.json расходится с прогонами: запустите scripts/evidence.py")
            return 1
        print(f"docs/evidence.json совпадает с прогонами: ключей {len(ev)}")
        return 0
    OUT.write_text(text, "utf-8")
    print(f"docs/evidence.json: ключей {len(ev)}")
    for k, x in ev.items():
        print(f"  {k:<28} {x['v']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
