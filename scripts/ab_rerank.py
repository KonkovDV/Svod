"""A/B реранкера: те же вопросы в гибридном режиме без реранкера и с ним → docs/eval/ab_rerank.json.

Запуск из корня: PYTHONPATH=src python3 scripts/ab_rerank.py (нужны модель эмбеддингов и scripts/get_reranker.sh).
Наборы: три набора контрольных вопросов (data/golden) и диалоги red team (data/redteam). Считаются верные исходы,
ответы другим пунктом и опасные исходы; для red team — отдельно контрольный набор, под который правила не меняли.
"""

import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SETS = ("golden", "stress", "held2")
DANGER = {"неверный ответ", "ответ без уточнения"}
RT_DANGER = ("ответ там, где ответа нет", "ответ без уточнения")


def run(off):
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
    env.pop("SVOD_NO_DENSE", None)
    if off:
        env["SVOD_NO_RERANK"] = "1"
    else:
        env.pop("SVOD_NO_RERANK", None)
    tmp = ROOT / "var" / "ab"
    tmp.mkdir(parents=True, exist_ok=True)
    rows = []
    for s in SETS:
        out = tmp / f"{s}.json"
        cmd = [sys.executable, "-m", "svod", "eval", f"data/golden/{s}.jsonl", "--json", str(out)]
        subprocess.run(cmd, cwd=ROOT, env=env, check=True, capture_output=True)  # noqa: S603 — аргументы из кода
        rows += json.loads(out.read_text("utf-8"))["rows"]
    rt_file = ROOT / "docs" / "eval" / "redteam_hybrid.json"
    saved = rt_file.read_bytes() if rt_file.exists() else None
    cmd = [sys.executable, "scripts/redteam.py", "--hybrid"]
    subprocess.run(cmd, cwd=ROOT, env=env, check=True, capture_output=True)  # noqa: S603 — аргументы из кода
    rt = json.loads(rt_file.read_text("utf-8"))
    if saved is not None:  # A/B не подменяет основной файл red team
        rt_file.write_bytes(saved)
    cats = Counter(r["cat"] for r in rows)
    sets = rt["sets"]
    return {
        "q_ok": cats["верно"],
        "q_wrong_clause": cats["неверный пункт"],
        "q_danger": sum(cats[d] for d in DANGER),
        "rt_ok": sum(s["верно"] for s in sets.values()),
        "rt_ctrl_ok": sets["контрольный"]["верно"],
        "rt_wrong_clause": sum(s["ответ другим пунктом"] for s in sets.values()),
        "rt_danger": sum(s[d] for s in sets.values() for d in RT_DANGER),
    }


def main():
    out = {"off": run(True), "on": run(False)}
    (ROOT / "docs" / "eval" / "ab_rerank.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=1) + "\n", "utf-8"
    )
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
