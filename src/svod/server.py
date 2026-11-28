"""Стенд: чат, аналитика для службы качества, имитация почты и JSON API на стандартной библиотеке.

В эксплуатации — тот же агент за FastAPI и адаптерами каналов (DION, почта).
"""

import hmac
import json
import logging
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import ROOT, cfg, llm, loop, report

log = logging.getLogger(__name__)
HERE = Path(__file__).parent
PAGES = {
    "/": "chat.html",
    "/quality": "quality.html",
    "/mail": "mail.html",
    "/proof": "proof.html",
    "/check": "check.html",
}


SECURITY = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "X-Robots-Tag": "noindex, nofollow",  # стенд открыт без входа, но в поисковики не попадает
    "Strict-Transport-Security": "max-age=15552000",  # браузер ходит на стенд только по HTTPS (по HTTP заголовок не действует)
    "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'",
}


def build_stamp():
    """Коммит, из которого собран стенд: файл BUILD (его пишет выкладка) или переменная SVOD_COMMIT."""
    p = ROOT / "BUILD"
    if p.exists():
        return p.read_text("utf-8").strip()[:40] or None
    return os.environ.get("SVOD_COMMIT") or None


CHECK_MAX = 50  # вопросов за один прогон на вкладке «Прогон»
FACES = {  # лицо «Свода»: у каждой вкладки и у каждого исхода ответа свой кадр
    f"/{n}.webp"
    for n in (
        "ambassador",
        "face-ok",
        "face-think",
        "face-mail",
        "face-sorry",
        "face-inbox",
        "face-stats",
        "face-lens",
        "face-timer",
    )
}
HEAD_OK = {*PAGES, *FACES, "/health", "/robots.txt", "/style.css"}
CLAUSE_META = ("id", "doc", "doc_title", "unit", "process", "no", "ref", "section", "section_title")  # без текста
RE_EMAIL = re.compile(r"([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")


def masked(obj):
    """Ответ без токена: адреса почты скрыты (i***@example.org), остальное как есть."""
    if isinstance(obj, str):
        return RE_EMAIL.sub(r"\1***@\2", obj)
    if isinstance(obj, list):
        return [masked(x) for x in obj]
    if isinstance(obj, dict):
        return {k: masked(v) for k, v in obj.items()}
    return obj


def serve(agent, host="0.0.0.0", port=8000):
    # Блокировка — на сессию, а не на весь сервер: пока модель несколько секунд пересказывает ответ одному сотруднику,
    # остальные не ждут. Почтовый ящик разбирает один поток за раз. База защищена собственной блокировкой (store.py).
    locks, guard, mail, runs, cache = {}, threading.Lock(), threading.Lock(), threading.Lock(), {}
    files = not os.environ.get("SVOD_IMAP_HOST")  # файловая почта: письмо со страницы /mail видно сразу

    def session_lock(sid):
        with guard:
            if len(locks) > 5000:
                locks.clear()
            return locks.setdefault(sid, threading.Lock())

    def poll(wait=True):
        if not mail.acquire(blocking=wait):  # почту уже разбирает другой поток: чат его не ждёт
            return []
        try:
            return loop.poll(agent.db, agent.cfg, agent.ix)
        finally:
            mail.release()

    def poller():  # агент сам забирает ответы службы качества из почты
        while True:
            time.sleep(agent.cfg.get("poll_seconds", 15))
            try:
                poll()
                loop.remind(agent.db, agent.cfg, agent.ix)
                loop.purge(agent.db, agent.cfg)  # срок хранения журнала, если он задан
            except (
                Exception
            ):  # разбор почты не должен остановить стенд: ошибка в журнал, следующая попытка по расписанию
                log.exception("разбор почты не удался")

    threading.Thread(target=poller, daemon=True).start()

    class H(BaseHTTPRequestHandler):
        timeout = 30  # соединение без данных не держит поток вечно

        def _send(self, body, ctype="application/json; charset=utf-8", code=200):
            if isinstance(body, bytes):
                data = body
            else:
                data = body.encode() if isinstance(body, str) else json.dumps(body, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            for k, v in SECURITY.items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":  # HEAD — те же заголовки без тела: так адрес проверяют мониторинг и формы
                self.wfile.write(data)

        def do_HEAD(self):
            # только адреса без побочных действий: HEAD /api/notices не должен забирать уведомления сотрудника
            if urlparse(self.path).path in HEAD_OK:
                return self.do_GET()
            self._send({"error": "метод не поддерживается"}, code=405)

        def do_GET(self):
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if u.path in PAGES:
                return self._send((HERE / PAGES[u.path]).read_text("utf-8"), "text/html; charset=utf-8")
            if u.path == "/robots.txt":
                return self._send("User-agent: *\nDisallow: /\n", "text/plain; charset=utf-8")
            if u.path == "/api/proof":  # подставные ошибки модели против настоящей проверки
                if "proof" not in cache:
                    cache["proof"] = report.proof(agent)
                return self._send(cache["proof"])
            if u.path in FACES:  # лицо «Свода»: приветствие чата, аватар ответов, шапка вкладок
                return self._send((HERE / u.path[1:]).read_bytes(), "image/webp")
            if u.path == "/style.css":
                return self._send((HERE / "style.css").read_text("utf-8"), "text/css; charset=utf-8")
            if u.path == "/api/clause":
                cid = q.get("id", "")
                c = agent.ix.by_id.get(cid)
                # без токена текст — только у пунктов, которые агент уже приводил в ответах: всю базу так не выкачать.
                # Остальным — название и раздел без текста, чтобы аналитика могла подписать шаги.
                if (
                    c
                    and not self._admin()
                    and not agent.db.one("select 1 from events where citations like ?", f'%"{cid}"%')
                ):
                    c = {k: c[k] for k in CLAUSE_META if k in c}
                return self._send(c or {"error": "нет такого пункта"}, code=200 if c else 404)
            if u.path == "/api/stats":
                s = report.stats(agent.db, agent.ix)
                if "radar" not in cache:  # регламенты на стенде не меняются: считаем один раз
                    cache["radar"] = report.radar(agent.ix, limit=12)
                s.update(
                    lint=report.lint(agent.ix, cfg().get("lint_ignore", [])),
                    clauses=len(agent.ix.clauses),
                    radar=cache["radar"],
                    dense=agent.ix.dense is not None,
                    model=llm.model_name() if llm.enabled() else None,
                    usage=dict(llm.USAGE),
                    external_docs=cache.setdefault("external", report.external_docs(agent)),
                    overdue=loop.overdue(agent.db, agent.cfg),
                    sla_hours=agent.cfg.get("quality_sla_hours", 48),
                    cost=report.cost(agent.db, agent.cfg),
                    pulse=report.pulse(agent.db, agent.ix, agent.docs),
                    retells=agent.db.one("select count(*) n, coalesce(sum(hits), 0) hits from retells"),
                )
                if not self._admin():  # без токена радар — без текстов пунктов: подразделение, номер и значения
                    s["radar"] = [
                        dict(x, **{k: {f: v for f, v in x[k].items() if f != "text"} for k in ("a", "b") if k in x})
                        for x in s["radar"]
                    ]
                return self._send(s if self._admin() else masked(s))
            if u.path == "/api/mail":
                box = loop.mailbox(agent.db)
                return self._send(box if self._admin() else masked(box))
            if u.path == "/api/notices":
                return self._send(agent.db.pop_notices(q.get("session", "")))
            if u.path == "/health":
                return self._send(
                    {
                        "ok": True,
                        "clauses": len(agent.ix.clauses),
                        "dense": agent.ix.dense is not None,
                        "rerank": agent.rr.name if agent.rr is not None else None,
                        "llm": llm.enabled(),
                        "model": llm.model_name() if llm.enabled() else None,
                        "documents": len(agent.docs),
                        "docs": len(agent.docs),
                        "mail_auto": True,
                        # штамп сборки: какой коммит и какая выгрузка регламентов работают на стенде (п. 4.6 Положения)
                        "commit": build_stamp(),
                        "corpus": getattr(agent.ix, "corpus_sha", None),
                        # очередь к модели: слоты, занятые, ждущие и сколько пересказов не дождались слота
                        "generation": dict(llm.GEN),
                        # предохранитель: сколько сбоев подряд, до какого времени модель на паузе, сколько раз включался
                        "breaker": dict(llm.BREAKER),
                    }
                )
            self._send({"error": "not found"}, code=404)

        def _admin(self):
            """Служебные действия (ответ за службу качества, проверка ответов, сводка) — по токену, если он задан."""
            token = os.environ.get("SVOD_ADMIN_TOKEN")
            return not token or hmac.compare_digest(self.headers.get("X-Admin-Token") or "", token)  # за равное время

        def do_POST(self):
            try:
                size = int(self.headers.get("Content-Length", 0))
            except ValueError:
                size = -1
            if not 0 <= size <= 65536:  # защита от огромного запроса; read(-1) читал бы до конца потока
                return self._send({"error": "слишком большой запрос"}, code=413)
            # только JSON: такой запрос чужая страница без разрешения сервера не отправит (защита отзывов от подделки)
            if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
                return self._send({"error": "нужен Content-Type: application/json"}, code=415)
            try:
                body = json.loads(self.rfile.read(size) or b"{}")
            except ValueError:
                body = None
            if not isinstance(body, dict):
                return self._send({"error": "ожидается JSON-объект"}, code=400)
            if self.path in ("/api/reply", "/api/review", "/api/digest") and not self._admin():
                return self._send({"error": "нужен токен администратора"}, code=403)
            try:
                if self.path == "/api/chat":
                    if files:
                        poll(wait=False)
                    sid = str(body.get("session", "web"))[:80]
                    with session_lock(sid):
                        return self._send(
                            agent.handle(
                                sid,
                                str(body.get("user", ""))[:200],
                                str(body.get("text", "")),
                                defer=bool(body.get("defer")),
                            )
                        )
                if self.path == "/api/check":  # контрольный прогон вопросов службы качества: без писем и без журнала
                    items = report.parse_check(str(body.get("text", ""))[:60000])[:CHECK_MAX]  # без лимита — нагрузка
                    with runs:  # прогоны не идут параллельно и не держат почту и чат
                        return self._send(report.check(agent, items))
                if self.path == "/api/refine":  # вторая фаза ответа: проверенный пересказ вместо мгновенной выдержки
                    sid = str(body.get("session", "web"))[:80]
                    return self._send(agent.refine(sid, int(body["event"]), lock=session_lock(sid)))
                if self.path == "/api/reply":  # имитация письма в переписке для стенда без почты
                    with mail:
                        loop.make_reply(
                            agent.db,
                            agent.cfg,
                            body["ticket"],
                            body["text"],
                            body.get("sender"),
                            body.get("cc"),
                            receipt=bool(body.get("receipt")),
                            headers={"Auto-Submitted": "auto-replied"} if body.get("auto") else None,
                        )
                        return self._send({"done": loop.poll(agent.db, agent.cfg, agent.ix)})
                # «был ли ответ полезен» — оценка сотрудника, как в нынешнем боте заказчика
                if self.path == "/api/feedback":
                    agent.db.q(
                        "insert or replace into feedback values(?,?,?)",
                        int(body["event"]),
                        time.time(),
                        1 if body.get("useful") else 0,
                    )
                    return self._send({"ok": True})
                if self.path == "/api/review":  # служба качества отмечает ответ верным или неверным
                    agent.db.q(
                        "insert or replace into reviews values(?,?,?,?)",
                        int(body["event"]),
                        time.time(),
                        body["verdict"],
                        body.get("comment", ""),
                    )
                    if body["verdict"] == "неверно":  # пересказ на этот вопрос из кэша больше не выдаём
                        agent.forget_retell(int(body["event"]))
                    return self._send({"ok": True})
                if self.path == "/api/digest":
                    return self._send({"text": loop.digest(agent.db, agent.cfg, agent.ix)})
            except (KeyError, ValueError, TypeError) as e:
                return self._send({"error": f"неверный запрос: {e}"}, code=400)
            self._send({"error": "not found"}, code=404)

        def log_message(self, *a):
            pass

    print(f"Свод: http://{host}:{port}  (аналитика для службы качества: /quality, почта-имитация: /mail)")
    # всплеск запросов не рвёт соединения
    ThreadingHTTPServer.request_queue_size, ThreadingHTTPServer.daemon_threads = (
        128,
        True,
    )
    ThreadingHTTPServer((host, port), H).serve_forever()
