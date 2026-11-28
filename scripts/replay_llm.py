"""Повтор прогона с моделью без видеокарты: записанные ответы модели проходят через текущий код агента и проверки.

  PYTHONPATH=src python3 scripts/replay_llm.py 10   →  docs/eval/replay_run10.json

Прогон на Kaggle сохраняет сырые ответы модели (kaggle_runN.raw.json: вопрос, выданные пункты, повтор, ответ). В открытый
репозиторий эти файлы не входят: в них дословные цитаты регламентов партнёра. Нужен свой прогон: make kaggle.
Здесь модель заменена этой записью: на тот же вопрос с теми же пунктами она «отвечает» тем же текстом. Так правка
проверки или сборки ответа оценивается за секунды и детерминированно. Чего запись не содержит, повтор не выдумывает:
если новый код запросил у модели то, чего в прогоне не было (другой набор пунктов, вторую попытку), ответ считается
непришедшим — сотрудник получает ответ словами пункта, — и такие случаи считаются отдельно.
"""

import json
import os
import re
import sys
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import svod  # noqa: E402
from svod import llm, loop, report  # noqa: E402
from svod.store import Store  # noqa: E402

SETS = (("golden", "eval"), ("stress", "stress"), ("held2", "held2"))
RE_PASSED = re.compile(r"проверку прошли (\d+) из (\d+)")


def main():
    run = sys.argv[1] if len(sys.argv) > 1 else "10"
    raw = json.loads((ROOT / "docs" / "eval" / f"kaggle_run{run}.raw.json").read_text("utf-8"))
    book = {}
    for r in raw:
        book.setdefault((r["q"], tuple(r["ids"]), bool(r.get("retry"))), r["out"])
    missing, calls = Counter(), Counter()

    def answer(question, clauses, glossary=(), unit=None, timeout=60, feedback=None, previous=None):
        key = (question, tuple(c["id"] for c in clauses), bool(feedback))
        calls["повторные" if feedback else "первые"] += 1
        if key not in book:
            missing["повтор, которого не было в прогоне" if feedback else "другие пункты"] += 1
            return None
        out = book[key]
        return json.loads(json.dumps(out)) if out is not None else None  # копия: агент правит ссылки на месте

    llm.enabled, llm.answer, llm.rephrase = (lambda: True), answer, (lambda *a, **k: None)
    os.chdir(ROOT)
    agent = svod.build(check=False)
    agent.cfg = dict(agent.cfg, max_tickets_per_hour=10**9, max_questions_per_minute=10**9)
    rows, traces = [], []
    last = {}
    handle = agent.handle

    def kept(sid, user, text, **k):
        r = handle(sid, user, text, **k)
        last[sid] = r
        return r

    agent.handle = kept
    for name, _ in SETS:
        tmp = Path(tempfile.mkdtemp())
        loop.VAR, agent.db = tmp, Store(str(tmp / "r.db"))
        last.clear()
        res = report.evaluate(agent, f"data/golden/{name}.jsonl")
        rows += res["rows"]
        traces += [r["trace"] for r in last.values()]
    via = [r for r in rows if r.get("mode") in ("model", "extract")]
    passed = [tuple(map(int, m.groups())) for t in traces for s in t for m in [RE_PASSED.search(s)] if m]
    out = {
        "run": int(run),
        "dense": agent.ix.dense is not None,
        "questions": len(rows),
        "ok": sum(r["cat"] == "верно" for r in rows),
        "asked": sum(r["cat"] == "нашёл и переспросил" for r in rows),
        "danger": sum(r["cat"] in ("неверный ответ", "ответ без уточнения") for r in rows),
        "answers_by_model_or_extract": len(via),
        "answers_paraphrased": sum(r.get("mode") == "model" for r in rows),
        "claims_shown": sum(k for k, _ in passed),
        "claims_total": sum(n for _, n in passed),
        "model_calls": dict(calls),
        "replayed_calls_missing": dict(missing),
    }
    (ROOT / "docs" / "eval" / f"replay_run{run}.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=1) + "\n", "utf-8"
    )
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
