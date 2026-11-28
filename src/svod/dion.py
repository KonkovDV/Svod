"""Адаптер DION: агент в корпоративном мессенджере, по официальной инструкции для разработчиков чат-ботов.

Токен: POST /platform/v1/token (почта и пароль технической учётной записи с ролью «Чат-бот»), живёт 12 часов.
Входящие: GET /chats/v2/getUpdates (long polling, offset = update_id + 1). Ответ: POST /chats/v2/sendMessage.
Кнопок в инструкции нет, поэтому варианты уходят нумерованным списком, а выбор принимается цифрой.
Ответ службы качества приходит сотруднику в тот же чат сам, без нового вопроса.

Ответ двухфазный, как в веб-чате: словами пункта сразу, проверенный пересказ простым языком — вторым сообщением,
когда его сверит код. Пересказ готовится в фоне, поэтому следующий вопрос сотрудника его не ждёт; если сотрудник
уже спросил о другом, пересказ прошлого ответа не приходит — ответ словами пункта у него уже есть.
"""

import contextlib
import html
import json
import threading
import time
import urllib.request
from urllib.parse import urlencode

from . import loop

RETOLD = "Простыми словами — каждое утверждение сверено с пунктом:"


class Dion:
    def __init__(self, base, email, password):
        self.base, self.email, self.password = base.rstrip("/"), email, password
        self.token, self.exp = None, 0.0

    def _req(self, method, path, body=None, auth=True):
        if auth and time.time() > self.exp:
            self._login()
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["Authorization"] = f"Bearer {self.token}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        with urllib.request.urlopen(req, timeout=70) as r:
            return json.loads(r.read() or b"{}")

    def _login(self):
        r = self._req("POST", "/platform/v1/token", {"email": self.email, "password": self.password}, auth=False)
        self.token, self.exp = r["access_token"], time.time() + 11 * 3600  # запас час до истечения 12 часов

    def updates(self, offset=0, timeout=30):
        q = urlencode({"offset": offset, "limit": 100, "timeout": timeout})
        return self._req("GET", "/chats/v2/getUpdates?" + q).get("result", [])

    def send(self, chat_id, text):
        return self._req(
            "POST",
            "/chats/v2/sendMessage",
            {"chat_id": chat_id, "text": html.escape(text)[:4096], "parse_mode": "HTML"},
        )


def render(r):
    """Ответ агента текстом для мессенджера: варианты цифрами, источники в конце."""
    text = r["text"]
    if r.get("options") and r["decision"] != "clarify":  # варианты уточнения уже пронумерованы в тексте
        text += "\n\n" + "\n".join(f"{i}. {o}" for i, o in enumerate(r["options"], 1))
    if r.get("citations") and r["decision"] != "escalated":
        text += "\n\nИсточники: " + "; ".join(f"[{i}] {c['doc']}, {c['ref']}" for i, c in enumerate(r["citations"], 1))
    return text


def second(agent, dion, chat_id, sid, first, lock, turns, turn):
    """Вторая фаза: пересказ простым языком после сверки. Без пересказа у сотрудника остаётся ответ словами пункта."""
    try:
        r = agent.refine(sid, first["event"], lock=lock)
    except Exception:  # сбой модели не должен останавливать бота
        return
    if not r.get("ok") or r["text"] == first["text"] or turns.get(sid) != turn:
        return
    if r["mode"] == "model":
        text = RETOLD + "\n\n" + render({**r, "decision": "answer", "options": []})
    else:  # модель не подтвердила ответ: присылаем только новую оговорку, ответ выше не повторяем
        extra = [p for p in r["text"].split("\n\n") if p not in first["text"]]
        if not extra:
            return
        text = "К ответу выше. " + "\n\n".join(extra)
    with contextlib.suppress(OSError):  # сеть или шлюз: ответ словами пункта уже доставлен
        dion.send(chat_id, text)


def run(agent, dion, once=False):
    offset, locks, turns, jobs = 0, {}, {}, []
    while True:
        for u in dion.updates(offset, timeout=0 if once else 30):
            offset = u["update_id"] + 1
            msg = u.get("message") or {}
            frm, chat, text = msg.get("from") or {}, msg.get("chat") or {}, (msg.get("text") or "").strip()
            if not text or frm.get("is_bot") or not chat.get("id"):
                continue
            sid = f"dion:{chat['id']}"
            lock = locks.setdefault(sid, threading.Lock())
            turns[sid] = turns.get(sid, 0) + 1
            with lock:  # пересказ прошлого ответа читает сессию под той же блокировкой
                # Почта сотрудника для копии письма берётся из корпоративного каталога; без него копии нет.
                r = agent.handle(sid, frm.get("email") or f"dion:{frm.get('id')}", text, defer=True)
            dion.send(chat["id"], render(r))
            if r.get("refine") and r.get("event") is not None:
                job = threading.Thread(
                    target=second, args=(agent, dion, chat["id"], sid, r, lock, turns, turns[sid]), daemon=True
                )
                job.start()
                jobs.append(job)
        jobs = [j for j in jobs if j.is_alive()]
        if once:  # тесты и разовый запуск: дождаться пересказов
            for j in jobs:
                j.join()
        loop.poll(agent.db, agent.cfg, agent.ix)
        for n in agent.db.take_notices("dion:"):
            try:
                dion.send(n["session"][len("dion:") :], n["text"])
            except OSError as e:  # сбой сети или шлюза (5xx): уведомление не теряется, повторим на следующем круге
                if getattr(e, "code", 500) >= 500:
                    agent.db.notify(n["session"], n["text"])
        if once:
            return offset
