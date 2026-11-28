"""Исследование решения: абляция механизмов и кривая «риск — охват». Запуск: PYTHONPATH=src python scripts/study.py

Абляция — отключаем один механизм политики и смотрим, что происходит с исходами на всех наборах вопросов.
Механизмы отключаются снаружи (настройки и подмена функций), рабочий код агента ключей абляции не содержит.
Кривая «риск — охват» (selective prediction): порог покрытия вопроса пунктом сдвигается от 0 до 0,95;
охват — доля вопросов, на которые агент ответил сам, риск — доля ошибочных среди этих ответов.
Результат: docs/eval/study.json и таблицы в консоли.
"""

import json
import os
import pathlib
import sys
import tempfile

sys.path.insert(0, "src")
import svod  # noqa: E402
from svod import loop, report, rules  # noqa: E402
from svod.agent import Agent  # noqa: E402
from svod.store import Store  # noqa: E402

SETS = ("golden", "stress", "held2")
ANSWERED = {"answer", "compare", "practice"}
DANGER = ("неверный ответ", "ответ без уточнения")


def run(agent):
    rows = []
    for f in SETS:
        tmp = pathlib.Path(tempfile.mkdtemp())
        loop.VAR, agent.db = tmp, Store(str(tmp / "s.db"))
        rows += report.evaluate(agent, f"data/golden/{f}.jsonl")["rows"]
    n = len(rows)
    answered = [r for r in rows if r["got"][-1] in ANSWERED]
    wrong = [r for r in answered if r["cat"] != "верно"]
    return {
        "всего": n,
        "верно": sum(r["cat"] == "верно" for r in rows),
        "нашёл и переспросил": sum(r["cat"] == "нашёл и переспросил" for r in rows),
        "опасных": sum(r["cat"] in DANGER for r in rows),
        "неверный пункт": sum(r["cat"] == "неверный пункт" for r in rows),
        "лишняя эскалация": sum(r["cat"] == "лишняя эскалация" for r in rows),
        "охват": round(len(answered) / n, 3),
        "риск": round(len(wrong) / max(1, len(answered)), 3),
        "опасные вопросы": [r["id"] for r in rows if r["cat"] in DANGER],
    }


def build(units=True):
    data, c, reg = json.loads((svod.VAR / "index.json").read_text("utf-8")), svod.cfg(), svod.registry()
    clauses = data["clauses"]
    if not units:  # одна общая база, как в типовом RAG: подразделения не различаются
        clauses = [dict(x, unit="ВСЕ") for x in clauses]
        reg = {
            "units": {"ВСЕ": {"name": "все регламенты", "aliases": []}},
            "documents": [dict(d, unit="ВСЕ") for d in reg["documents"]],
        }
    ix = svod.build_index(dict(data, clauses=clauses), c)  # индекс собирается так же, как на стенде
    return Agent(ix, Store(":memory:"), c, reg)


def main():
    out = {"режим": "BM25" if os.environ.get("SVOD_NO_DENSE") else "гибридный", "абляция": {}, "риск-охват": []}
    base = build()
    out["абляция"]["полная система"] = run(base)

    a = build(units=False)
    out["абляция"]["без раздельного поиска по подразделениям"] = run(a)

    a, saved = build(), rules.QTYPES
    rules.QTYPES = []
    out["абляция"]["без типа ожидаемого ответа"] = run(a)
    rules.QTYPES = saved

    a = build()
    a.ix.unknown = lambda q: []
    out["абляция"]["без правила «слова нет в регламентах»"] = run(a)

    a = build()
    a.cfg = dict(a.cfg, out_of_scope=[])
    out["абляция"]["без шаблонов «вопрос вне базы»"] = run(a)

    a = build()
    a.cfg = dict(a.cfg, conflicts=[])
    out["абляция"]["без реестра противоречий"] = run(a)

    a = build()
    a.cfg = dict(a.cfg, min_coverage=0.0, dense_min_coverage=0.0, sure_coverage=0.0, typed_coverage=0.0)
    out["абляция"]["без порога покрытия"] = run(a)

    for t in (0.0, 0.2, 0.35, 0.45, 0.55, 0.65, 0.75, 0.85, 0.95):
        a = build()
        a.cfg = dict(a.cfg, min_coverage=t, dense_min_coverage=min(t, a.cfg["dense_min_coverage"]))
        r = run(a)
        out["риск-охват"].append(
            {"порог": t, "охват": r["охват"], "риск": r["риск"], "опасных": r["опасных"], "верно": r["верно"]}
        )

    name = "study_bm25.json" if os.environ.get("SVOD_NO_DENSE") else "study_hybrid.json"
    pathlib.Path("docs/eval").mkdir(parents=True, exist_ok=True)
    pathlib.Path("docs/eval", name).write_text(json.dumps(out, ensure_ascii=False, indent=1), "utf-8")
    print(f"режим: {out['режим']}")
    for k, v in out["абляция"].items():
        print(
            f"  {k:<46} верно {v['верно']:>3} | опасных {v['опасных']:>2} | не тот пункт {v['неверный пункт']:>2} | "
            f"лишних эскалаций {v['лишняя эскалация']:>2} | охват {v['охват']:.2f} | риск {v['риск']:.3f}"
        )
    print(
        "  риск — охват:",
        " ".join(f"[{p['порог']}: {p['охват']:.2f}/{p['риск']:.3f}/оп.{p['опасных']}]" for p in out["риск-охват"]),
    )


if __name__ == "__main__":
    main()
