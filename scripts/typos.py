"""Контрольные вопросы с одной опечаткой: исходы с исправлением опечаток (settings: spell) и без него.

Запуск из корня: PYTHONPATH=src python3 scripts/typos.py [--hybrid] [--make]
  --make    заново собрать data/typos/questions.jsonl из трёх наборов data/golden (генератор детерминирован);
  --hybrid  смысловой поиск вместе с BM25 (по умолчанию только BM25).
Пишет docs/eval/typos_bm25.json или docs/eval/typos_hybrid.json: итог по исходам без исправления и с ним.

Опечатка — одна на вопрос, в одном слове предмета (от пяти букв, не сокращение и не название подразделения; первая
и последняя буквы верны): соседняя клавиша ЙЦУКЕН, пропуск буквы, повтор буквы, перестановка соседних букв или
безударная гласная («а» вместо «о», «е» вместо «и»). Ожидания у вопроса те же, что у исходного.
"""

import json
import os
import random
import re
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
from svod import loop, report  # noqa: E402
from svod.agent import Agent  # noqa: E402
from svod.search import _KEY  # noqa: E402
from svod.store import Store  # noqa: E402

OUT = ROOT / "data" / "typos" / "questions.jsonl"
SOUND = {"а": "о", "о": "а", "е": "и", "и": "е"}
DANGER = ("неверный ответ", "ответ без уточнения")


def neighbours(ch):
    r, x = _KEY[ch]
    return [
        c for c, (r2, x2) in _KEY.items() if c != ch and abs(r2 - r) <= 1 and abs(x2 - x) <= 1 and (r2, x2) != (r, x)
    ]


def typo(word, rnd):
    for _ in range(20):
        kind, i = rnd.choice(("sub", "del", "dup", "swap", "sound")), rnd.randrange(1, len(word) - 1)
        ch = word[i].lower()
        if kind == "sub" and ch in _KEY:
            return word[:i] + rnd.choice(neighbours(ch)) + word[i + 1 :]
        if kind == "del":
            return word[:i] + word[i + 1 :]
        if kind == "dup":
            return word[:i] + word[i] + word[i:]
        if kind == "swap" and word[i] != word[i + 1]:
            return word[:i] + word[i + 1] + word[i] + word[i + 2 :]
        if kind == "sound" and ch in SOUND:
            return word[:i] + SOUND[ch] + word[i + 1 :]
    return word


def make():
    rnd = random.Random(2811)  # noqa: S311 — набор для прогона, не криптография
    units = [p for u in svod.registry()["units"].values() for p in u["aliases"]]
    rows = []
    for s in ("golden", "stress", "held2"):
        for line in (ROOT / "data" / "golden" / f"{s}.jsonl").read_text("utf-8").splitlines():
            if not line.strip() or line.startswith("#"):
                continue
            t = json.loads(line)
            ws = [
                m
                for m in re.finditer(r"[А-ЯЁа-яё]{5,}", t["q"])
                if not m.group(0).isupper() and not any(re.search(p, m.group(0).lower()) for p in units)
            ]
            if ws:
                m = rnd.choice(ws)
                rows.append(
                    dict(t, id=f"{s}:{t['id']}", q=t["q"][: m.start()] + typo(m.group(0), rnd) + t["q"][m.end() :])
                )
    OUT.parent.mkdir(parents=True, exist_ok=True)
    head = (
        "# Контрольные вопросы с одной опечаткой: собраны scripts/typos.py --make из data/golden, ожидания — исходные\n"
    )
    OUT.write_text(head + "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", "utf-8")
    print(f"{len(rows)} вопросов → {OUT.relative_to(ROOT)}")


def main():
    if "--make" in sys.argv or not OUT.exists():
        make()
    tmp = Path(tempfile.mkdtemp())
    loop.VAR = tmp  # письма прогона не попадают в рабочий var/
    data = json.loads((ROOT / "var" / "index.json").read_text("utf-8"))
    res = {"mode": "hybrid" if HYBRID else "bm25"}
    for spell in (False, True):
        c = dict(svod.cfg(), spell=spell)
        agent = Agent(svod.build_index(data, c), Store(str(tmp / f"t{spell}.db")), c, svod.registry())
        rows = report.evaluate(agent, OUT)["rows"]
        cats = Counter(r["cat"] for r in rows)
        key = "spell" if spell else "plain"
        res[key] = dict(cats, всего=len(rows), опасных=sum(cats[d] for d in DANGER))
        res[key + "_rows"] = [{k: r[k] for k in ("id", "cat", "got", "cited")} for r in rows]
        print(
            f"{res['mode']:6} {'с исправлением' if spell else 'без исправления':16} "
            + json.dumps(res[key], ensure_ascii=False)
        )
    out = ROOT / "docs" / "eval" / f"typos_{res['mode']}.json"
    out.write_text(json.dumps(res, ensure_ascii=False, indent=1) + "\n", "utf-8")
    print(f"→ {out.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
