"""Команды: ingest | confluence | embed | ask | chat | serve | dion | reply | poll | digest | stats | lint | radar |
recall | check | eval | demo."""

import argparse
import json
import logging
import os
import sys
import time
from pathlib import Path

from . import ROOT, VAR, build, cfg, loop, registry, report


def show(r):
    print(f"[{r['decision']}{' / ' + r['mode'] if r.get('mode') else ''}] {r['text']}")
    for n in r.get("notices", []):
        print("  (уведомление)", n)
    for i, c in enumerate(r.get("citations", []), 1):
        print(f"  [{i}] {c['id']} — {c['doc']}, {c['ref']}")
    for s in r.get("trace", []):
        print("   ·", s)


def main(argv=None):
    p = argparse.ArgumentParser(prog="svod", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("ingest").add_argument("folder", nargs="?", default="data/regulations")
    sub.add_parser("embed")
    cf = sub.add_parser("confluence", help="загрузить регламенты из пространства Confluence вместо папки DOCX")
    cf.add_argument("base", help="адрес Confluence, например https://wiki.example.org")
    cf.add_argument("space", help="ключ пространства с регламентами")
    a = sub.add_parser("ask")
    a.add_argument("text")
    a.add_argument("--session", default="cli")
    a.add_argument("--user", default="employee@example.org")
    sub.add_parser("chat")
    sv = sub.add_parser("serve")
    sv.add_argument("--port", type=int, default=8000)
    sv.add_argument("--host", default="0.0.0.0", help="127.0.0.1 — только за обратным прокси (nginx)")
    sub.add_parser("dion")
    sub.add_parser("mcp", help="MCP-сервер через stdin/stdout: агент как инструмент корпоративного ассистента")
    r = sub.add_parser("reply")
    r.add_argument("ticket")
    r.add_argument("text")
    r.add_argument("--sender", default=None)
    for name in ("poll", "digest", "stats", "lint", "radar", "recall"):
        sub.add_parser(name)
    pg = sub.add_parser("purge", help="удалить журнал старше срока хранения, стереть адреса в старых обращениях")
    pg.add_argument("--days", type=int, default=None, help="срок в днях (по умолчанию settings: retention_days)")
    bk = sub.add_parser("backup", help="копия базы обращений и разъяснений на ходу, без остановки стенда")
    bk.add_argument("--to", default=None, help="папка копий (по умолчанию var/backup)")
    bk.add_argument("--keep", type=int, default=14, help="сколько последних копий хранить")
    c = sub.add_parser("check", help="экспертиза новой редакции регламента до публикации")
    c.add_argument("path")
    c.add_argument("--doc", default=None, help="id документа из config/registry.json, если его не видно из имени файла")
    d = sub.add_parser("demo", help="наполнить журнал стенда демонстрационной историей вопросов")
    d.add_argument("--clear", action="store_true", help="убрать демонстрационную историю")
    e = sub.add_parser("eval")
    e.add_argument("path", nargs="?", default="data/golden/golden.jsonl")
    e.add_argument("--json", default=None, help="сохранить подробный отчёт")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if args.cmd == "ingest":
        from .ingest import ingest

        data, missing = ingest(args.folder, registry(), VAR / "index.json")
        print(
            f"пунктов: {len(data['clauses'])}, расшифровок: {len(data['glossary'])}, версия корпуса: {data['corpus_sha']}"
        )
        meta = VAR / "dense.json"
        if meta.exists() and json.loads(meta.read_text("utf-8")).get("corpus_sha") != data["corpus_sha"]:
            print("регламенты изменились: пересчитайте векторы смыслового поиска — `svod embed`")
        for m in missing:
            print("НЕ НАЙДЕН файл для:", m)
        return 1 if missing else 0
    if args.cmd == "confluence":
        from .confluence import ingest_confluence

        data, rep = ingest_confluence(args.base, args.space, registry(), VAR / "index.json")
        for r in rep:
            print(f"  {r['page']}: {r['status']}")
        print(
            f"пунктов: {len(data['clauses'])}, документов: {len(data['documents'])}, версия корпуса: {data['corpus_sha']}"
        )
        return 0 if data["clauses"] else 1
    if args.cmd == "embed":
        from . import dense

        data = json.loads((VAR / "index.json").read_text("utf-8"))
        model = dense.load(ROOT / cfg().get("dense_model", "models/multilingual-e5-small"), cfg())
        if model is None:
            print("Нет модели или пакетов: scripts/get_model.sh и pip install -r requirements-dense.txt")
            return 1
        t0 = time.time()
        vec = model.embed([model.p_prefix + c["crumb"] + "\n" + c["text"] for c in data["clauses"]])
        import numpy as np

        np.save(VAR / "dense.npy", vec)
        (VAR / "dense.json").write_text(
            json.dumps({"model": model.name, "corpus_sha": data["corpus_sha"], "dim": int(vec.shape[1])})
        )
        print(f"векторы: {vec.shape[0]} × {vec.shape[1]}, модель {model.name}, {time.time() - t0:.1f} с")
        return 0
    if args.cmd == "purge":
        from .store import Store

        res = loop.purge(Store(str(VAR / "svod.db")), cfg(), args.days)
        print(f"удалено реплик журнала: {res['events']}, обращений без адреса сотрудника: {res['tickets']}")
        return 0
    if args.cmd == "backup":  # разъяснения службы качества и журнал — единственное, что нельзя пересобрать из DOCX
        from .store import Store

        path = Store(str(VAR / "svod.db")).backup(args.to or VAR / "backup", args.keep)
        print(f"копия базы: {path} ({path.stat().st_size // 1024} КБ)")
        return 0
    agent = build()
    if args.cmd == "ask":
        show(agent.handle(args.session, args.user, args.text))
    elif args.cmd == "chat":
        print("Свод. Пустая строка — выход.")
        while t := input("> ").strip():
            loop.poll(agent.db, agent.cfg, agent.ix)
            show(agent.handle("chat", "employee@example.org", t))
    elif args.cmd == "serve":
        from .server import serve

        serve(agent, host=args.host, port=args.port)
    elif args.cmd == "mcp":
        from .mcp import serve as serve_mcp

        logging.getLogger().handlers.clear()  # stdout занят протоколом: журнал — только в stderr
        logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
        serve_mcp(agent)
    elif args.cmd == "dion":
        from .dion import Dion, run

        run(
            agent,
            Dion(
                os.environ.get("SVOD_DION_URL", "https://bots-api.dion.vc"),
                os.environ["SVOD_DION_EMAIL"],
                os.environ["SVOD_DION_PASSWORD"],
            ),
        )
    elif args.cmd == "reply":
        loop.make_reply(agent.db, agent.cfg, args.ticket, args.text, args.sender)
        print(loop.poll(agent.db, agent.cfg, agent.ix))
    elif args.cmd == "poll":
        print(loop.poll(agent.db, agent.cfg, agent.ix))
    elif args.cmd == "digest":
        print(loop.digest(agent.db, agent.cfg, agent.ix))
    elif args.cmd == "stats":
        print(json.dumps(report.stats(agent.db, agent.ix), ensure_ascii=False, indent=1))
    elif args.cmd == "lint":
        print(json.dumps(report.lint(agent.ix, cfg().get("lint_ignore", [])), ensure_ascii=False, indent=1))
    elif args.cmd == "radar":
        for x in report.radar(agent.ix):
            print(
                f"[{x['kind']}] {x['a']['doc']}, {x['a']['ref']}: {', '.join(x['a']['values'])}  ⟷  "
                f"{x['b']['doc']}, {x['b']['ref']}: {', '.join(x['b']['values'])}  ({x['why']})"
            )
    elif args.cmd == "recall":
        print("уведомлено по ответам:", loop.recall(agent.db, agent.cfg, agent.ix))
    elif args.cmd == "check":
        import unicodedata

        from .ingest import parse_docx

        name = unicodedata.normalize("NFC", Path(args.path).name).lower()
        doc = next(
            (
                d
                for d in registry()["documents"]
                if d["id"] == args.doc or (not args.doc and d["match"].lower() in name)
            ),
            None,
        )
        if not doc:
            print("Не понял, редакция какого документа это. Укажите --doc с id из config/registry.json")
            return 1
        new_clauses = parse_docx(args.path, doc)
        res = report.impact(agent.ix, agent.db, new_clauses, doc["id"])
        print(
            f"Новая редакция «{doc['title']}»: изменено пунктов {len(res['changed'])}, исключено {len(res['removed'])}, "
            f"добавлено {len(res['added'])}"
        )
        for ch in res["changed"]:
            print(f"  {ch['ref']}\n    было:  {ch['was']}\n    стало: {ch['now']}")
        print(f"Разъяснений службы качества на перепроверку: {len(res['notes_to_review'])}")
        for n in res["notes_to_review"]:
            print(f"  №{n['id']}: {n['question']}")
        print(
            f"Ответов сотрудникам по изменённым пунктам за 180 дней: {res['answers_to_recall']} "
            f"(уведомления получат: {res['people_to_notify']})"
        )
        again = report.recheck(agent, new_clauses, doc["id"])
        print(
            f"Было и стало: из {again['questions']} вопросов к документу (контрольные и из журнала) "
            f"ответ изменится на {len(again['changed'])}"
        )
        for d in again["changed"]:
            w, n = d["was"], d["now"]
            print(f"  «{d['question']}»\n    было:  {w['decision']} {w['ref'] or ''} {w['short']}")
            print(f"    стало: {n['decision']} {n['ref'] or ''} {n['short']}")
    elif args.cmd == "demo":
        print(report.seed_demo(agent, clear=args.clear))
    elif args.cmd == "eval":
        import tempfile

        from .store import Store

        # чистая база и своя папка писем: прогон не зависит от стенда и не засоряет его почту
        tmp = Path(tempfile.mkdtemp())
        loop.VAR, agent.db = tmp, Store(str(tmp / "eval.db"))
        res = report.evaluate(agent, args.path)
        for row in res["rows"]:
            mark = "OK  " if row["cat"] == "верно" else "FAIL"
            print(
                mark,
                row["id"],
                f"[{row['group']}]",
                row["cat"],
                "| ждали",
                row["want"],
                row["cite"],
                "| получили",
                row["got"],
                row["cited"][:2],
            )
        for g, s in res["summary"].items():
            print(f"{g}: " + ", ".join(f"{k} {v}" for k, v in s.items()))
        if args.json:
            res["meta"] = report.run_meta(agent, args.path)  # что именно прогнали: набор, корпус, поиск, коммит
            Path(args.json).write_text(json.dumps(res, ensure_ascii=False, indent=1), "utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
