"""Коннекторы внедрения на подставных серверах: Confluence (регламенты) и Mailpit (почта службы качества).

Тесты не требуют регламентов заказчика: страницы Confluence собраны из синтетического текста.
"""

import json
import os
import tempfile
import threading
import unittest
import urllib.parse
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import svod
from svod import loop
from svod.agent import Agent
from svod.confluence import ingest_confluence, storage_items
from svod.store import Store

PAGE_A = """<h1>1. Заявка на закупку</h1>
<p>1.1. Заявку на закупку создаёт Инициатор закупки (ИЗ) в учётной системе.</p>
<p>1.2. Заявка должна быть подана не менее чем за 5 рабочих дней до нужной даты поставки.</p>
<p>1.3. Закупка без согласованной заявки запрещена. Исключение – письменное распоряжение директора.</p>
<h1>2. Согласование</h1>
<p>2.1. Согласование заявки:</p><ol><li>проверка бюджета;</li><li>подпись Руководителя отдела снабжения.</li></ol>
<ac:structured-macro ac:name="code"><ac:plain-text-body><![CDATA[print("не текст регламента")]]></ac:plain-text-body></ac:structured-macro>
<table><tbody><tr><th>Обязательно</th><th>При наличии</th></tr><tr><td>счёт</td><td>договор</td></tr></tbody></table>"""
PAGE_B = """<h1>1. Заявка на закупку</h1><p>1.1. Заявку на закупку создаёт Главный инженер.</p>
<p>1.2. Заявка должна быть подана за 2 недели до нужной даты поставки.</p>"""


class Confluence(BaseHTTPRequestHandler):
    def do_GET(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        start = int(q.get("start", ["0"])[0])
        pages = [
            {
                "id": "101",
                "title": "Закупки отдела снабжения",
                "body": {"storage": {"value": PAGE_A}},
                "version": {"number": 7, "when": "2026-11-20T10:00:00Z"},
                "metadata": {"labels": {"results": [{"name": "unit-снаб"}]}},
                "_links": {"webui": "/display/QM/Supply"},
            },
            {
                "id": "102",
                "title": "Закупки отдела эксплуатации",
                "body": {"storage": {"value": PAGE_B}},
                "version": {"number": 3},
                "metadata": {"labels": {"results": [{"name": "unit-эксп"}]}},
                "_links": {},
            },
            {
                "id": "103",
                "title": "Старая редакция закупок",
                "body": {"storage": {"value": PAGE_B}},
                "metadata": {"labels": {"results": [{"name": "unit-эксп"}, {"name": "status-отменён"}]}},
            },
        ]
        assert self.headers["Authorization"] == "Bearer secret"
        chunk = pages[start : start + 2]  # сервер отдаёт по две страницы: коннектор должен пройти все
        body = {"results": chunk, "_links": {"next": "/rest/api/content?start=2"} if start == 0 else {}}
        data = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


class Mailpit(BaseHTTPRequestHandler):
    inbox, marked = [], []

    def _json(self, obj):
        data = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.startswith("/api/v1/search"):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)["query"][0]
            assert "is:unread" in q
            return self._json({"messages": [{"ID": i} for i, _ in Mailpit.inbox if i not in Mailpit.marked]})
        mid = self.path.split("/")[4]
        raw = dict(Mailpit.inbox)[mid]
        self.send_response(200)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_PUT(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if body.get("Read"):
            Mailpit.marked += body["IDs"]
        self._json({"ok": True})

    def log_message(self, *a):
        pass


def start(handler):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


REG = {
    "units": {
        "СНАБ": {"name": "Отдел снабжения", "aliases": ["снабжени"]},
        "ЭКСП": {"name": "Отдел эксплуатации", "aliases": ["эксплуатаци"]},
    },
    "documents": [{"id": "SUPPLY", "match": "отдела снабжения", "title": "Закупки отдела снабжения", "unit": "СНАБ"}],
}


class Connectors(unittest.TestCase):
    def test_storage_format_to_paragraphs(self):
        items = storage_items(PAGE_A)
        texts = [i[1] for i in items if i[0] == "p"]
        self.assertIn("2. Согласование", texts)
        self.assertIn(("p", "проверка бюджета;", "1.", "0"), items)
        self.assertFalse(any("print" in t for t in texts))  # код в макросе — не текст
        self.assertIn(("table", [["Обязательно", "При наличии"], ["счёт", "договор"]]), items)

    def test_wiki_page_without_clause_numbers_is_numbered_by_headings(self):
        from svod.ingest import parse_items

        html = "<h2>Согласование</h2><p>Смету согласует финансовый контролёр.</p><p>Срок — 3 рабочих дня.</p>"
        html += "<ul><li>в учётной системе;</li></ul><h2>Закрытие</h2><p>Проект закрывает руководитель проекта.</p>"
        doc = {"id": "W", "title": "Вики", "unit": "СНАБ", "no_title_line": True}
        clauses = {c["no"]: c for c in parse_items(storage_items(html), doc)}
        self.assertEqual(clauses["1.2"]["text"].splitlines()[0], "Срок — 3 рабочих дня.")
        self.assertIn("• в учётной системе;", clauses["1.2"]["text"])
        self.assertEqual((clauses["2.1"]["section_title"], clauses["2.1"]["ref"]), ("Закрытие", "п. 2.1"))

    def test_confluence_space_becomes_the_agent_knowledge_base(self):
        srv, url = start(Confluence)
        os.environ["SVOD_CONFLUENCE_TOKEN"] = "secret"
        tmp = Path(tempfile.mkdtemp())
        try:
            data, rep = ingest_confluence(url, "QM", REG, tmp / "index.json")
        finally:
            os.environ.pop("SVOD_CONFLUENCE_TOKEN", None)
            srv.shutdown()
        self.assertEqual({d["id"] for d in data["documents"]}, {"SUPPLY", "CF-102"})  # отменённая редакция не загружена
        self.assertTrue(any("пропущена" in r["status"] for r in rep))
        ids = {c["id"] for c in data["clauses"]}
        self.assertTrue({"SUPPLY#1.3", "SUPPLY#2.1", "CF-102#1.2"} <= ids)
        loop.VAR = tmp
        reg = svod.with_sources(REG, data)
        cfg = dict(svod.cfg(), max_tickets_per_hour=10**6, max_questions_per_minute=10**6, conflicts=[])
        agent = Agent(svod.build_index(data, cfg), Store(str(tmp / "c.db")), cfg, reg)
        r = agent.handle("c1", "u@example.org", "За сколько до даты поставки должна быть подана заявка на закупку?")
        self.assertEqual(r["decision"], "clarify")  # у двух отделов сроки разные
        r = agent.handle("c1", "u@example.org", "Отдел снабжения")
        self.assertIn("5 рабочих дней", r["text"])
        self.assertEqual(r["citations"][0]["url"], url + "/display/QM/Supply")  # источник открывается в Confluence

    def test_quality_reply_is_read_from_mailpit(self):
        from helpers import HAVE_DOCS, make_agent

        if not HAVE_DOCS:
            self.skipTest("нужны регламенты задачи")
        agent, tmp = make_agent()
        r = agent.handle("m1", "user@example.org", "Можно ли перенести лицензию на другое юрлицо при реорганизации?")
        row = agent.db.one("select * from tickets where id=?", r["ticket"])
        m = EmailMessage()
        m["From"], m["To"] = agent.cfg["quality_senders"][0], agent.cfg["bot_email"]
        m["Subject"], m["In-Reply-To"], m["Message-ID"] = (
            f"Re: [Свод {r['ticket']}]",
            row["msgid"],
            "<mp-1@quality.local>",
        )
        m.set_content("Перенос оформляется новым договором.")
        Mailpit.inbox = [("mp-1", m.as_bytes())]
        srv, url = start(Mailpit)
        os.environ["SVOD_MAILPIT_URL"] = url
        try:
            self.assertEqual(loop.poll(agent.db, agent.cfg, agent.ix)[-1][1], "сохранено как разъяснение")
            self.assertEqual(
                loop.poll(agent.db, agent.cfg, agent.ix), []
            )  # прочитанное письмо второй раз не разбирается
        finally:
            os.environ.pop("SVOD_MAILPIT_URL", None)
            srv.shutdown()
        self.assertEqual(Mailpit.marked, ["mp-1"])


if __name__ == "__main__":
    unittest.main()


class ControlRun(unittest.TestCase):
    """Контрольный прогон службы качества: её вопросы и ожидания, без писем и без следа в журнале стенда."""

    def test_quality_service_questions_are_checked_without_letters(self):
        from helpers import HAVE_DOCS, make_agent
        from svod import report

        if not HAVE_DOCS:
            self.skipTest("нужны регламенты задачи")
        agent, tmp = make_agent()
        text = (
            "вопрос;ожидание;пункт\n"
            "Кто согласует смету в Дирекции ИБ? | ответ | п. 11.5\n"
            "За сколько до подачи конкурса должен быть инициирован расчёт? | уточнение\n"
            "Можно ли перенести лицензию на другое юрлицо при реорганизации? | ответ\n"
            "# комментарий\n"
            "Какая у меня будет премия за сделку? | вне базы\n"
        )
        res = report.check(agent, report.parse_check(text))
        self.assertEqual(res["total"], 4)
        verdicts = [r["verdict"] for r in res["rows"]]
        self.assertEqual(verdicts, ["совпало", "совпало", "осторожнее ожидания", "совпало"])
        self.assertFalse((tmp / "outbox").exists() and list((tmp / "outbox").glob("Q-*.eml")))  # писем нет
        self.assertEqual(agent.db.one("select count(*) n from events")["n"], 0)  # журнал стенда не тронут
