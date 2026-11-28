"""Прогон трёх наборов вопросов с моделью за OpenAI-совместимым адресом и отчёт: исходы, пересказы, токены, цена.

  SVOD_LLM_URL=... SVOD_LLM_MODEL=... SVOD_LLM_KEY=... PYTHONPATH=src python3 scripts/eval_llm.py <метка>
  →  docs/eval/llm_<метка>.json

Тот же прогон, что и на Kaggle, но для любого адреса модели: локального Ollama или vLLM, шлюза вроде OpenRouter.
"""

import json
import os
import re
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import svod  # noqa: E402
from svod import llm, loop, report  # noqa: E402
from svod.store import Store  # noqa: E402

SETS = ("golden", "stress", "held2")
RE_PASSED = re.compile(r"проверку прошли (\d+) из (\d+)")
DANGER = ("неверный ответ", "ответ без уточнения")


def main():
    tag = sys.argv[1] if len(sys.argv) > 1 else "model"
    if not llm.enabled():
        sys.exit("задайте SVOD_LLM_URL и SVOD_LLM_MODEL")
    os.chdir(ROOT)
    agent = svod.build(check=False)
    last, handle = {}, agent.handle

    def kept(sid, user, text, **k):
        r = handle(sid, user, text, **k)
        last[sid] = r
        return r

    agent.handle = kept
    rows, samples, t0 = [], [], time.time()
    for name in SETS:
        tmp = Path(tempfile.mkdtemp())
        loop.VAR, agent.db = tmp, Store(str(tmp / "e.db"))
        last.clear()
        res = report.evaluate(agent, f"data/golden/{name}.jsonl")
        rows += res["rows"]
        for row, r in zip(res["rows"], last.values(), strict=True):
            samples.append(
                {
                    "id": row["id"],
                    "cat": row["cat"],
                    "mode": r.get("mode"),
                    "ms": r["ms"],
                    "text": r["text"],
                    "trace": [s for s in r["trace"] if "Модел" in s or "Проверка" in s or "Понял" in s],
                }
            )
    via = [s for s in samples if s["mode"] == "model" or any("Проверка" in t or "Модель" in t for t in s["trace"])]
    passed = [tuple(map(int, m.groups())) for s in via for t in s["trace"] for m in [RE_PASSED.search(t)] if m]
    out = {
        "model": llm.model_name(),
        "url_host": re.sub(r"^https?://([^/]+).*$", r"\1", os.environ["SVOD_LLM_URL"]),
        "questions": len(rows),
        "ok": sum(r["cat"] == "верно" for r in rows),
        "asked": sum(r["cat"] == "нашёл и переспросил" for r in rows),
        "danger": sum(r["cat"] in DANGER for r in rows),
        "via_model": len(via),
        "paraphrased": sum(s["mode"] == "model" for s in via),
        "claims_ok": sum(k for k, _ in passed),
        "claims_total": sum(n for _, n in passed),
        "median_s": round(statistics.median(s["ms"] for s in via) / 1000, 1) if via else None,
        "p90_s": round(sorted(s["ms"] for s in via)[int(len(via) * 0.9)] / 1000, 1) if via else None,
        "seconds": round(time.time() - t0),
        "usage": dict(llm.USAGE),
        "rows": rows,
        "samples": samples,
    }
    (ROOT / "docs" / "eval" / f"llm_{tag}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), "utf-8")
    brief = {k: v for k, v in out.items() if k not in ("rows", "samples")}
    print(json.dumps(brief, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
