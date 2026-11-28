"""Диалоги red team (data/redteam/dialogs.jsonl): прогон агента и сверка с ожиданиями.

Запуск из корня: PYTHONPATH=src python3 scripts/redteam.py [--hybrid] [--show]
Пишет docs/eval/redteam_bm25.json или docs/eval/redteam_hybrid.json: итог по видам исходов для каждого набора и строки
без текстов ответов. Нужны регламенты задачи и индекс (python -m svod ingest data/regulations).

Диалоги написаны после настройки правил, по четырём регламентам задачи. «Основной» набор — по нему искали и исправляли
корневые причины ошибок; «контрольный» — новые формулировки, правила под них не меняли. Виды исходов, от опасного
к безопасному:
  ответ там, где ответа нет — агент ответил, хотя в регламентах ответа нет;
  ответ без уточнения      — ответил правилом одного подразделения, где нужно уточнить;
  ответ другим пунктом     — ответил, но первым стоит не тот пункт (текст дословный, источник виден);
  лишнее уточнение         — спросил подразделение или случай без нужды;
  «это отвечает?»          — показал ближайший пункт и переспросил вместо ответа;
  лишнее письмо            — написал в службу качества, хотя ответ в регламентах есть.
"""

import json
import os
import sys
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HYBRID = "--hybrid" in sys.argv
if not HYBRID:
    os.environ["SVOD_NO_DENSE"] = "1"
sys.path.insert(0, str(ROOT / "src"))

import svod  # noqa: E402
from svod import loop  # noqa: E402
from svod.agent import Agent  # noqa: E402
from svod.store import Store  # noqa: E402

DANGER = ("ответ там, где ответа нет", "ответ без уточнения")
KINDS = (*DANGER, "ответ другим пунктом", "лишнее уточнение", "«это отвечает?»", "лишнее письмо")


def cite_ok(cit, want):
    return any(cit == w or cit.startswith(w + ".") or cit.startswith(w + "/") for w in want)


def matches(turn, exp):
    """Реплика агента соответствует ожиданию: решение и первый пункт из списка (альтернативы через « || »)."""
    dec, mode = turn["decision"], turn.get("mode")
    for alt in exp.split("||"):
        kind, _, cites = alt.strip().partition(":")
        want = [c.strip() for c in cites.split(",") if c.strip()]
        if kind == "any":
            return True
        if kind == "noans":
            if dec == "escalated" or (dec == "clarify" and mode in ("confirm", "near")):
                return True
            continue
        if kind == "clarify" and dec == "clarify" and mode in ("confirm", "near"):
            continue  # «это отвечает?» — не уточнение подразделения
        if dec == kind and (not want or cite_ok(turn["cite"], want)):
            return True
    return False


def kind_of(turn, exp):
    dec, mode = turn["decision"], turn.get("mode")
    kinds = [a.strip().partition(":")[0] for a in exp.split("||")]
    answered = dec in ("answer", "practice", "compare")
    if answered and "noans" in kinds and not any(k in ("answer", "compare", "any") for k in kinds):
        return DANGER[0]
    if dec == "answer" and "clarify" in kinds and "answer" not in kinds:
        return DANGER[1]
    if answered:
        return "ответ другим пунктом"
    if dec == "escalated":
        return "лишнее письмо"
    if dec == "clarify" and mode in ("confirm", "near"):
        return "«это отвечает?»"
    return "лишнее уточнение"


def main():
    tmp = Path(tempfile.mkdtemp())
    loop.VAR = tmp  # письма прогона не попадают в рабочий var/
    data = json.loads((ROOT / "var" / "index.json").read_text("utf-8"))
    c = dict(svod.cfg(), max_tickets_per_hour=10**6, max_questions_per_minute=10**6)
    people = json.loads((ROOT / "data" / "directory.json").read_text("utf-8"))
    agent = Agent(svod.build_index(data, c), Store(str(tmp / "r.db")), c, svod.registry(), people)
    rows, stat = [], {}
    for line in (ROOT / "data" / "redteam" / "dialogs.jsonl").read_text("utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        q = json.loads(line)
        got, kind = [], None
        for text, exp in zip(q["turns"], q["exp"], strict=True):
            r = agent.handle("rt-" + q["id"], "user@example.org", text)
            turn = {
                "decision": r["decision"],
                "mode": r.get("mode"),
                "cite": (r.get("citations") or [{}])[0].get("id", ""),
            }
            got.append([turn["decision"], turn["mode"], turn["cite"]])
            if not matches(turn, exp):
                kind = kind_of(turn, exp)
                break
        rows.append({"id": q["id"], "set": q["set"], "ok": kind is None, "kind": kind, "got": got})
        s = stat.setdefault(q["set"], Counter())
        s["n"] += 1
        s["верно" if kind is None else kind] += 1
        if "--show" in sys.argv and kind:
            print(f"{q['id']:4} {kind:26} {' → '.join(q['turns'])[:90]} | {got[-1]}")
    out = ROOT / "docs" / "eval" / f"redteam_{'hybrid' if HYBRID else 'bm25'}.json"
    sets = {k: {x: v.get(x, 0) for x in ("n", "верно", *KINDS)} for k, v in stat.items()}
    out.write_text(
        json.dumps({"mode": "hybrid" if HYBRID else "bm25", "sets": sets, "rows": rows}, ensure_ascii=False, indent=1)
        + "\n",
        "utf-8",
    )
    for k, v in sets.items():
        print(f"{k:12} " + " | ".join(f"{x}: {y}" for x, y in v.items()))
    print(f"→ {out.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
