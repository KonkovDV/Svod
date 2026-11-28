"""Интеграции на подставных серверах: локальная модель (честная и «врущая») и DION Bot API."""

import html
import json
import os
import re
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from helpers import HAVE_DOCS, make_agent
from svod import loop
from svod.dion import RETOLD, Dion, run


def start(handler):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


class Base(BaseHTTPRequestHandler):
    def _json(self, obj):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def body(self):
        return json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")

    def log_message(self, *a):
        pass


class FakeLLM(Base):
    """OpenAI-совместимый сервер: пересказывает первое предложение первого пункта.
    mode: honest — честно; lie — меняет числа; bracket — ссылка в квадратных скобках; refuse — «пункты не отвечают»."""

    mode = "honest"

    def do_POST(self):
        user = self.body()["messages"][1]["content"]
        block = user.split("Пункты регламентов:\n", 1)[1].split("\n\n")[0]
        head, text = block.split("\n", 1)
        cid = re.match(r"\[([^\]]+)\]", head).group(1)
        first = re.split(r"(?<=[.;:])\s", text.strip())[0]
        claim = re.sub(r"\d+", lambda m: str(int(m.group()) + 2), first) if FakeLLM.mode == "lie" else first
        cite = f"[{cid}]" if FakeLLM.mode == "bracket" else cid
        if FakeLLM.mode == "flip":  # переворачивает смысл: запрет, которого нет в цитате
            claim = "Нельзя: " + first
        out = {"answerable": FakeLLM.mode != "refuse", "claims": [{"text": claim, "cite": [cite], "quote": first}]}
        self._json({"choices": [{"message": {"content": json.dumps(out, ensure_ascii=False)}}]})


class FakeDion(Base):
    updates, sent = [], []

    def do_POST(self):
        b = self.body()
        if self.path == "/platform/v1/token":
            return self._json({"access_token": "tok", "user": {"id": "bot"}})
        assert self.headers["Authorization"] == "Bearer tok"
        FakeDion.sent.append(b)
        self._json({"ok": True})

    def do_GET(self):
        u, FakeDion.updates = FakeDion.updates, []
        self._json({"ok": True, "result": u})


def msg(uid, chat, text):
    return {
        "update_id": uid,
        "message": {
            "message_id": f"m{uid}",
            "chat": {"id": chat},
            "from": {"id": "u-" + chat, "is_bot": False, "name": "Сотрудник"},
            "text": text,
        },
    }


@unittest.skipUnless(HAVE_DOCS, "положите регламенты .docx в data/regulations")
class Integrations(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.agent, cls.tmp = make_agent()

    def test_model_retells_and_checker_blocks_lies(self):
        srv, url = start(FakeLLM)
        os.environ["SVOD_LLM_URL"] = url
        try:
            q = "В ДБРЦТ в какой срок после подписания договора РП создаёт смету?"
            r = self.agent.handle("m1", "u@example.org", q)
            self.assertEqual((r["decision"], r["mode"], r["checks"]), ("answer", "model", []))
            FakeLLM.mode = "lie"
            r = self.agent.handle("m2", "u@example.org", q)
            self.assertEqual(r["mode"], "extract")  # пересказ с выдуманным числом не показан
            self.assertTrue(any("числа не из источника" in p for p in r["checks"]))
            FakeLLM.mode = "bracket"
            self.assertEqual(self.agent.handle("m3", "u@example.org", q)["mode"], "model")  # «[ID]» нормализуется
            FakeLLM.mode = "flip"
            r = self.agent.handle("m5", "u@example.org", q)
            self.assertEqual(r["mode"], "extract")
            self.assertTrue(any("смысл расходится" in p for p in r["checks"]))
            FakeLLM.mode = "refuse"
            r = self.agent.handle("m4", "u@example.org", q)  # совпадение высокое: выдержка с оговоркой
            self.assertEqual((r["decision"], r["mode"]), ("answer", "extract"))
            self.assertIn("модель не подтвердила", r["text"])
        finally:
            FakeLLM.mode = "honest"
            os.environ.pop("SVOD_LLM_URL", None)
            srv.shutdown()

    def test_dion_dialog_and_quality_reply_in_messenger(self):
        srv, url = start(FakeDion)
        dion = Dion(url, "bot@example.org", "secret")
        try:
            FakeDion.updates = [msg(7, "c1", "За сколько до подачи конкурса должен быть инициирован расчёт?")]
            self.assertEqual(run(self.agent, dion, once=True), 8)  # offset = update_id + 1
            self.assertIn("О каком подразделении", html.unescape(FakeDion.sent[-1]["text"]))
            FakeDion.updates = [msg(8, "c1", "Техническая дирекция")]
            run(self.agent, dion, once=True)
            self.assertIn("2 недели", html.unescape(FakeDion.sent[-1]["text"]))
            FakeDion.updates = [msg(9, "c2", "Положен ли мне отгул после командировки в выходные?")]
            run(self.agent, dion, once=True)
            tid = self.agent.db.one("select id from tickets where session='dion:c2'")["id"]
            loop.make_reply(
                self.agent.db, self.agent.cfg, tid, "Отгул оформляется по заявлению, согласуйте с руководителем."
            )
            FakeDion.updates = []
            run(self.agent, dion, once=True)  # агент сам забирает ответ из почты и пишет сотруднику
            last = FakeDion.sent[-1]
            self.assertEqual(last["chat_id"], "c2")
            self.assertIn("Служба качества ответила", html.unescape(last["text"]))
        finally:
            srv.shutdown()

    def test_dion_answer_arrives_at_once_then_checked_retelling(self):
        srv, url = start(FakeDion)
        llm_srv, llm_url = start(FakeLLM)
        os.environ["SVOD_LLM_URL"] = llm_url
        dion = Dion(url, "bot@example.org", "secret")
        try:
            FakeDion.sent.clear()
            q = "В ДБРЦТ в какой срок после подписания договора РП создаёт смету?"
            FakeDion.updates = [msg(20, "c3", q)]
            run(self.agent, dion, once=True)
            first, retold = (html.unescape(m["text"]) for m in FakeDion.sent)
            self.assertNotIn(RETOLD, first)  # сразу — словами пункта, модель ещё не отвечала
            self.assertIn("Источники:", first)
            self.assertTrue(retold.startswith(RETOLD))  # вторым сообщением — пересказ, сверенный кодом
            self.assertIn("Источники:", retold)
            FakeDion.sent.clear()
            FakeLLM.mode = "refuse"  # модель не подтвердила: приходит только оговорка, ответ не повторяется
            FakeDion.updates = [msg(21, "c4", q)]
            run(self.agent, dion, once=True)
            self.assertEqual(len(FakeDion.sent), 2)
            note = html.unescape(FakeDion.sent[1]["text"])
            self.assertTrue(note.startswith("К ответу выше."))
            self.assertIn("модель не подтвердила", note)
            self.assertNotIn("Источники:", note)
        finally:
            FakeLLM.mode = "honest"
            os.environ.pop("SVOD_LLM_URL", None)
            srv.shutdown()
            llm_srv.shutdown()


class Citations(unittest.TestCase):
    def test_model_citation_formats_never_jump_to_another_document(self):
        from svod.agent import Agent

        ids = ["IB-PRESALE#5.2.3", "IB-PRESALE#5.2.2", "IB-PROJECT#33.1"]
        self.assertEqual(
            Agent._norm_cites(["[IB-PRESALE#5.2.3]", "п. 33.1"], ids), ["IB-PRESALE#5.2.3", "IB-PROJECT#33.1"]
        )
        self.assertEqual(
            Agent._norm_cites(["IB-PRESALE 5.2.3, IB-PRESALE#5.2.2"], ids), ["IB-PRESALE#5.2.3", "IB-PRESALE#5.2.2"]
        )
        self.assertEqual(Agent._norm_cites(["IB-PRESALE#33.1"], ids), ["IB-PRESALE#33.1"])  # не подменять документ
        self.assertEqual(Agent._norm_cites(["IB-PROJECT#33.1"], ["IB-PRESALE#5.2.3"]), ["IB-PRESALE#5.2.3"])

    def test_table_header_plus_item_quote(self):
        from svod.verify import quote_in

        t = "Карточка проекта:\nОбязательно: - Итоговое ТКП или конкурсную заявку; - Проект договора с заказчиком;"
        self.assertTrue(quote_in("Обязательно: - Проект договора с заказчиком;", t))
        self.assertFalse(quote_in("Обязательно: - Проект договора с поставщиком;", t))


if __name__ == "__main__":
    unittest.main()


class ModelTimeout(unittest.TestCase):
    """Модель на процессоре отвечает дольше минуты: ожидание задаётся настройкой, а не зашито в коде."""

    def test_timeout_comes_from_settings_and_falls_back_to_default(self):
        from svod import llm

        old = os.environ.pop("SVOD_LLM_TIMEOUT", None)
        try:
            self.assertEqual(llm._timeout(60), 60)
            os.environ["SVOD_LLM_TIMEOUT"] = "300"
            self.assertEqual(llm._timeout(60), 300)
            os.environ["SVOD_LLM_TIMEOUT"] = "минута"
            self.assertEqual(llm._timeout(60), 60)
        finally:
            os.environ.pop("SVOD_LLM_TIMEOUT", None)
            if old is not None:
                os.environ["SVOD_LLM_TIMEOUT"] = old
