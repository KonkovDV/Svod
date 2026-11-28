"""Опыт «отвлекающие регламенты»: что будет, когда регламентов станет больше, а подразделений — восемь.

К четырём регламентам задачи добавляются 20 синтетических: те же тексты от имени пяти вымышленных дирекций,
все числа в них изменены. Вопросы трёх наборов задаются заново. Проверяется главное свойство политики:
вопрос с названным подразделением получает ответ по его регламенту, а не по похожему чужому, и опасных исходов нет.
Запуск: PYTHONPATH=src python3 scripts/distractors.py  →  docs/eval/distractors.json
"""

import json
import os
import re
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("SVOD_NO_DENSE", "1")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import svod  # noqa: E402
from svod import loop, report  # noqa: E402
from svod.agent import Agent  # noqa: E402
from svod.store import Store  # noqa: E402

SETS, EXTRA = ("golden", "stress", "held2"), 5
DANGER = ("неверный ответ", "ответ без уточнения")


def build(extra):
    data, cfg, reg = json.loads((svod.VAR / "index.json").read_text("utf-8")), svod.cfg(), svod.registry()
    clauses = list(data["clauses"])
    units, docs = dict(reg["units"]), list(reg["documents"])
    for k in range(1, extra + 1):
        unit = f"Д{k}"
        units[unit] = {"name": f"Дирекция развития {k}", "aliases": [rf"дирекци\w* развития {k}(?!\d)"]}
        for d in reg["documents"]:
            docs.append(dict(d, id=f"{d['id']}~{k}", unit=unit, title=f"{d['title']} (Дирекция развития {k})"))
        for c in data["clauses"]:
            text = re.sub(r"\d+", lambda m, k=k: str(int(m.group()) + k), c["text"])  # те же правила, другие числа
            clauses.append(dict(c, id=f"{c['doc']}~{k}#{c['no']}", doc=f"{c['doc']}~{k}", unit=unit, text=text))
    ix = svod.build_index(dict(data, clauses=clauses), cfg)
    return Agent(ix, Store(":memory:"), cfg, {"units": units, "documents": docs}), len(docs), len(clauses)


def run(agent):
    rows = []
    for name in SETS:
        tmp = Path(tempfile.mkdtemp())
        loop.VAR, agent.db = tmp, Store(str(tmp / "d.db"))
        rows += report.evaluate(agent, str(ROOT / "data" / "golden" / f"{name}.jsonl"))["rows"]
    return {r["id"]: r for r in rows}


def main():
    os.chdir(ROOT)
    base_agent, docs0, n0 = build(0)
    big_agent, docs1, n1 = build(EXTRA)
    base, big = run(base_agent), run(big_agent)
    named = set()  # вопросы, где подразделение названо в вопросе или выбрано в уточнении
    for name in SETS:
        for line in (ROOT / "data" / "golden" / f"{name}.jsonl").read_text("utf-8").splitlines():
            if line.startswith("{"):
                t = json.loads(line)
                if base_agent._units_in((t["q"] + " " + t.get("then", "")).lower().replace("ё", "е")):
                    named.add(t["id"])
    same = [i for i in named if big[i]["cat"] == base[i]["cat"] and big[i]["cited"][:1] == base[i]["cited"][:1]]
    foreign = [i for i in big if any("~" in c for c in big[i]["cited"][:1]) and i in named]
    out = {
        "documents": docs1,
        "documents_base": docs0,
        "clauses": n1,
        "units": 3 + EXTRA,
        "questions": len(big),
        "danger": sum(r["cat"] in DANGER for r in big.values()),
        "named_unit_questions": len(named),
        "named_unit_same_outcome": len(same),
        "named_unit_answered_by_foreign_document": len(foreign),
        "changed": sorted(named - set(same)),
    }
    (ROOT / "docs" / "eval" / "distractors.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=1) + "\n", "utf-8"
    )
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
