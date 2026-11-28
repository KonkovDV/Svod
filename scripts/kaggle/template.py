# Свод: прогон на видеокарте Kaggle. Сервер модели — Ollama, модель — t-tech/T-lite-it-2.1 (Apache-2.0, GGUF Q4_K_M).
# Шаги: распаковка проекта, установка Ollama, загрузка модели, тесты без модели, контрольные вопросы с моделью,
# ответы с замером времени и расходом токенов. Отчёты складываются в /kaggle/working/out.
import base64
import io
import json
import os
import subprocess
import sys
import tarfile
import time
import urllib.request

W, T0 = "/kaggle/working", time.time()
MODEL = "hf.co/t-tech/T-lite-it-2.1-GGUF:Q4_K_M"


def sh(cmd, check=True, env=None):
    print(f"\n[{time.time() - T0:6.0f} с] $ {cmd}", flush=True)
    r = subprocess.run(cmd, shell=True, text=True, capture_output=True, env=env)
    print(r.stdout[-6000:], r.stderr[-3000:], flush=True)
    if check and r.returncode:
        raise SystemExit(f"НЕ УДАЛОСЬ: {cmd}")
    return r.stdout


PAYLOAD = "@@PAYLOAD@@"
RUN = "@@RUN@@"

tarfile.open(fileobj=io.BytesIO(base64.b64decode(PAYLOAD)), mode="r:gz").extractall(W)
os.chdir(f"{W}/svod")
os.makedirs(f"{W}/out", exist_ok=True)
base = dict(os.environ, PYTHONPATH="src")
sh("nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv", check=False)
sh("python -m svod ingest data/regulations", env=base)
sh("python -m unittest discover -s tests 2>&1 | tail -5", check=False, env=base)  # без модели: базовая линия
sh("pip install -q onnxruntime tokenizers && bash scripts/get_model.sh && python -m svod embed", check=False, env=base)

sh(
    "apt-get -qq update > /dev/null && apt-get -qq install -y zstd > /dev/null", check=False
)  # установщику Ollama нужен zstd
sh("curl -fsSL https://ollama.com/install.sh | sh && ollama --version")
srv = subprocess.Popen("OLLAMA_CONTEXT_LENGTH=8192 ollama serve > /kaggle/working/ollama.log 2>&1", shell=True)
for _ in range(90):
    try:
        urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=2)
        break
    except Exception:
        time.sleep(1)
sh(f"ollama pull {MODEL}")
sh("ollama --version; ollama ps", check=False)

env = dict(base, SVOD_LLM_URL="http://127.0.0.1:11434/v1", SVOD_LLM_MODEL=MODEL)
os.environ.update(env)
sys.path.insert(0, "src")
import pathlib  # noqa: E402
import tempfile  # noqa: E402

import svod  # noqa: E402
from svod import llm, loop, report  # noqa: E402
from svod.store import Store  # noqa: E402

t = time.time()
warm = llm.answer("Кто отвечает за закрытие проекта?", svod.build(check=False).ix.clauses[:1], timeout=300)
print("прогрев модели:", round(time.time() - t, 1), "с, ответ по схеме:", warm is not None, flush=True)
for k in ("calls", "retries", "rephrases", "prompt_tokens", "completion_tokens", "failed"):
    llm.USAGE[k] = 0  # прогрев в расход не идёт

RAW, _answer = [], llm.answer


def _logged(question, clauses, *a, **k):  # сырые ответы модели — для разбора отказов проверки
    out = _answer(question, clauses, *a, **k)
    RAW.append({"q": question, "ids": [c["id"] for c in clauses], "retry": bool(k.get("feedback")), "out": out})
    return out


llm.answer = _logged
tmp = pathlib.Path(tempfile.mkdtemp())
loop.VAR = tmp
agent = svod.build(check=False)
agent.db = Store(str(tmp / "e.db"))
print("смысловой поиск:", agent.ix.dense is not None, flush=True)

LAST, _handle = {}, agent.handle


def _kept(sid, user, text, **k):  # последний ответ каждой сессии — это и есть ответ на контрольный вопрос
    r = _handle(sid, user, text, **k)
    LAST[sid] = r
    return r


agent.handle = _kept
samples, t_all = [], time.time()
for name, out in (("golden", "eval"), ("stress", "stress"), ("held2", "held2")):
    LAST.clear()
    res = report.evaluate(agent, f"data/golden/{name}.jsonl")
    json.dump(res, open(f"{W}/out/kaggle_run{RUN}.{out}.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    for g, s in res["summary"].items():
        print(name, g, s, flush=True)
    qs = [json.loads(x) for x in open(f"data/golden/{name}.jsonl", encoding="utf-8") if x.startswith("{")]
    for q, row, r in zip(qs, res["rows"], LAST.values(), strict=True):
        samples.append(
            {
                "id": q["id"],
                "q": q["q"],
                "cat": row["cat"],
                "decision": r["decision"],
                "mode": r.get("mode"),
                "checks": r.get("checks"),
                "ms": r["ms"],
                "text": r["text"],
                "cited": [c["id"] for c in r["citations"]],
                "trace": [s for s in r["trace"] if "Модел" in s or "Проверка" in s or "Понял" in s],
            }
        )
usage = dict(llm.USAGE, questions=len(samples), seconds=round(time.time() - t_all), gpu="Tesla T4", model=MODEL)
json.dump(samples, open(f"{W}/out/kaggle_run{RUN}.samples.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
json.dump(RAW, open(f"{W}/out/kaggle_run{RUN}.raw.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
json.dump(usage, open(f"{W}/out/kaggle_run{RUN}.usage.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
modes = {}
for s in samples:
    modes[s["mode"]] = modes.get(s["mode"], 0) + 1
print("режимы ответов:", modes, flush=True)
print("расход:", usage, flush=True)
srv.terminate()
sh(f"rm -rf {W}/svod", check=False)  # регламенты в выводе ноутбука не оставляем
