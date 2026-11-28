"""Замеры скорости и масштаба → docs/eval/bench.json. Запуск из корня проекта: PYTHONPATH=src python3 scripts/bench.py

Три замера, все без модели пересказа:
1. ход агента на всех контрольных вопросах — только BM25 и гибридный поиск (если посчитаны векторы);
2. тот же корпус, размноженный в 80 раз (порядка 300 регламентов), только BM25;
3. 120 одновременных запросов к стенду: время, ошибки, дубликаты обращений в службу качества.
"""

import json
import os
import socket
import statistics
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import svod  # noqa: E402
from svod import loop  # noqa: E402
from svod.agent import Agent  # noqa: E402
from svod.search import Index  # noqa: E402
from svod.store import Store  # noqa: E402

SETS = ("golden", "stress", "held2")
FREE = {"max_tickets_per_hour": 10**9, "max_questions_per_minute": 10**9}  # замер — не поток от одного сотрудника


def questions():
    out = []
    for name in SETS:
        for line in (ROOT / "data" / "golden" / f"{name}.jsonl").read_text("utf-8").splitlines():
            if line.startswith("{"):
                out.append(json.loads(line)["q"])
    return out


def pct(values, p):
    values = sorted(values)
    return round(values[min(len(values) - 1, int(len(values) * p))], 1)


def turn_times(agent, qs):
    out = []
    for i, q in enumerate(qs):
        t0 = time.perf_counter()
        agent.handle(f"bench-{i}", "bench@example.org", q)
        out.append((time.perf_counter() - t0) * 1000)
    return out


def fresh(agent):
    tmp = Path(tempfile.mkdtemp())
    loop.VAR, agent.db = tmp, Store(str(tmp / "bench.db"))
    agent.cfg = dict(agent.cfg, **FREE)
    return agent


def speed(qs):
    out = {}
    for mode in ("bm25", "hybrid", "rerank"):  # rerank — гибридный поиск и реранкер (scripts/get_reranker.sh)
        if mode == "bm25":
            os.environ["SVOD_NO_DENSE"] = "1"
        else:
            os.environ.pop("SVOD_NO_DENSE", None)
        if mode == "rerank":
            os.environ.pop("SVOD_NO_RERANK", None)
        else:
            os.environ["SVOD_NO_RERANK"] = "1"
        t0 = time.perf_counter()
        agent = svod.build(check=False)
        build_ms = (time.perf_counter() - t0) * 1000
        if mode != "bm25" and agent.ix.dense is None or mode == "rerank" and agent.rr is None:
            continue  # векторы не посчитаны или нет модели реранкера: этот режим не меряем
        turn_times(fresh(agent), qs[:10])  # прогрев: загрузка модели эмбеддингов и кешей
        ms = turn_times(fresh(agent), qs)
        out[mode] = {
            "questions": len(qs),
            "median_ms": round(statistics.median(ms), 1),
            "p95_ms": pct(ms, 0.95),
            "index_build_ms": round(build_ms),
        }
    os.environ["SVOD_NO_DENSE"] = os.environ["SVOD_NO_RERANK"] = "1"  # масштаб и нагрузка — ядро на BM25
    return out


def scale(qs, factor=80):
    data, cfg = json.loads((svod.VAR / "index.json").read_text("utf-8")), svod.cfg()
    clauses = []
    for k in range(factor):
        for c in data["clauses"]:
            clauses.append(dict(c, id=f"{c['id']}~{k}", doc=f"{c['doc']}~{k}") if k else c)
    t0 = time.perf_counter()
    ix = Index(clauses, data["glossary"], cfg.get("synonyms", []), aliases=cfg.get("aliases", []))
    build_s = time.perf_counter() - t0
    agent = fresh(Agent(ix, Store(":memory:"), cfg, svod.registry()))
    ms = turn_times(agent, qs[:60])
    return {
        "factor": factor,
        "clauses": len(clauses),
        "questions": 60,
        "median_ms": round(statistics.median(ms), 1),
        "p95_ms": pct(ms, 0.95),
        "index_build_s": round(build_s, 1),
    }


def concurrency(n=120):
    """n запросов разом: половина — один и тот же вопрос без ответа (должно получиться одно обращение, а не n/2)."""
    from svod.server import serve

    agent = fresh(svod.build(check=False))
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    threading.Thread(target=serve, args=(agent, "127.0.0.1", port), daemon=True).start()
    time.sleep(0.6)
    known, gap = "Кто согласует смету в Дирекции ИБ?", "Можно ли перенести лицензию на другое юрлицо при реорганизации?"

    def ask(i):
        body = json.dumps({"session": f"c{i}", "user": f"u{i}@example.org", "text": gap if i % 2 else known}).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/chat", body, {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read())["decision"]
        except urllib.error.HTTPError as e:
            return "ошибка: " + e.read().decode("utf-8", "replace")[:200]

    t0 = time.perf_counter()
    with ThreadPoolExecutor(n) as pool:
        got = list(pool.map(ask, range(n)))
    seconds = time.perf_counter() - t0
    return {
        "requests": n,
        "seconds": round(seconds, 2),
        "errors": sum(d not in ("answer", "escalated") for d in got),
        "error_samples": sorted({d for d in got if d.startswith("ошибка")})[:3],
        "tickets_for_same_question": agent.db.one("select count(*) n from tickets where kind='gap'")["n"],
    }


def main():
    os.chdir(ROOT)
    os.environ["SVOD_NO_DENSE"] = "1"
    qs = questions()
    out = {"speed": speed(qs), "scale": scale(qs), "concurrency": concurrency(), "python": sys.version.split()[0]}
    out["cpu_count"] = os.cpu_count()
    (ROOT / "docs" / "eval" / "bench.json").write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n", "utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
