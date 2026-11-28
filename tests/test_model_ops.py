"""Эксплуатация модели пересказа: персональные данные не уходят модели, предохранитель при сбоях, запасная модель."""

import json
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from helpers import HAVE_DOCS, make_agent
from svod import llm

GOOD = {
    "claims": [
        {
            "text": "Смету согласует руководитель проекта.",
            "quote": "x",
            "cite": ["IB-PROJECT#11.5"],
        }
    ],
    "lead": "Смету согласует РП.",
    "answerable": True,
}


class Recorder(BaseHTTPRequestHandler):
    """Подставная модель: запоминает запросы; модель "broken" отвечает ошибкой 500."""

    bodies = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        Recorder.bodies.append(body)
        if body.get("model") == "broken":
            self.send_response(500)
            self.end_headers()
            return
        data = json.dumps({"choices": [{"message": {"content": json.dumps(GOOD, ensure_ascii=False)}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


RETELL = {
    "claims": [
        {
            "text": "РП создаёт смету в течение 3 рабочих дней после подписания договора.",
            "quote": "После подписания договора РП создаёт Смету в учётной системе в течение 3 рабочих дней.",
            "cite": ["DBRCT-PROJECT#10.2"],
        }
    ],
    "lead": "В течение 3 рабочих дней.",
    "answerable": True,
}


class Judge(BaseHTTPRequestHandler):
    """Подставная модель: пересказ проходит проверку кодом, а судья отвечает по Judge.ok."""

    ok, judged = True, 0

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        if body["response_format"]["json_schema"]["name"] == "judge":
            Judge.judged += 1
            out = {"results": [{"n": 1, "ok": Judge.ok, "problem": "" if Judge.ok else "в цитате срок другой"}]}
        else:
            out = RETELL
        data = json.dumps({"choices": [{"message": {"content": json.dumps(out, ensure_ascii=False)}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


class Masking(unittest.TestCase):
    def test_personal_data_is_replaced_by_labels_and_restored(self):
        q = "Иванов И. И. (ivan.petrov@corp.ru, +7 916 123-45-67, СНИЛС 123-456-789 01): кто согласует смету?"
        masked, found = llm.mask(q)
        for value in ("Иванов", "ivan.petrov@corp.ru", "916", "123-456-789"):
            self.assertNotIn(value, masked)
        self.assertIn("кто согласует смету", masked)
        self.assertEqual(llm.unmask(masked, found), q)

    def test_regulation_numbers_are_not_personal_data(self):
        q = "За сколько рабочих дней до 30.11 и при доле 30% РП по п. 8.4 согласует смету?"
        self.assertEqual(llm.mask(q), (q, {}))


@unittest.skipUnless(HAVE_DOCS, "положите регламенты .docx в data/regulations")
class ModelOperations(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.agent, cls.tmp = make_agent()
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Recorder)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        self.saved = {k: os.environ.get(k) for k in ("SVOD_LLM_URL", "SVOD_LLM_MODEL", "SVOD_LLM_FALLBACK_MODEL")}
        os.environ["SVOD_LLM_URL"] = self.url
        Recorder.bodies.clear()
        llm.BREAKER.update(fails=0, until=0.0)

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        llm.BREAKER.update(fails=0, until=0.0)

    def test_personal_data_in_the_question_does_not_reach_the_model(self):
        q = "Кто согласует смету? Пишу от Иванов И. И., почта ivan.petrov@corp.ru, телефон 8 916 123 45 67"
        clause = self.agent.ix.by_id["IB-PROJECT#11.5"]
        out = llm.answer(q, [clause])
        self.assertIsNotNone(out)
        llm.rephrase(q, ["Согласование сметы"])  # переформулировка тоже уходит модели
        sent = json.dumps(Recorder.bodies, ensure_ascii=False)
        for value in ("ivan.petrov@corp.ru", "Иванов", "916"):
            self.assertNotIn(value, sent)
        self.assertIn("[EMAIL_1]", sent)

    def test_fallback_model_is_asked_when_the_main_one_fails(self):
        os.environ.update(SVOD_LLM_MODEL="broken", SVOD_LLM_FALLBACK_MODEL="backup")
        self.agent.handle("f1", "u@example.org", "Кто согласует смету в Дирекции ИБ?")
        self.assertEqual([b["model"] for b in Recorder.bodies][:3], ["broken", "broken", "backup"])

    def test_after_repeated_failures_the_model_is_paused_and_the_answer_comes_from_the_clause(self):
        os.environ["SVOD_LLM_MODEL"] = "broken"  # запасной нет: каждый вопрос — сбой
        for i in range(3):  # по умолчанию три сбоя подряд включают паузу
            self.agent.handle(f"b{i}", "u@example.org", "Кто согласует смету в Дирекции ИБ?")
        asked = len(Recorder.bodies)
        t0 = time.time()
        r = self.agent.handle("b9", "u@example.org", "Кто согласует смету в Дирекции ИБ?")
        self.assertEqual(len(Recorder.bodies), asked)  # модель на паузе не вызывалась
        self.assertEqual((r["decision"], r["mode"]), ("answer", "extract"))
        self.assertTrue(any("несколько сбоев подряд" in s for s in r["trace"]))
        self.assertLess(time.time() - t0, 2)


@unittest.skipUnless(HAVE_DOCS, "положите регламенты .docx в data/regulations")
class MeaningJudge(unittest.TestCase):
    Q = "В ДБРЦТ в какой срок после подписания договора РП создаёт смету?"

    @classmethod
    def setUpClass(cls):
        cls.agent, cls.tmp = make_agent()
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Judge)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        os.environ["SVOD_LLM_URL"] = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        os.environ.pop("SVOD_LLM_URL", None)
        cls.srv.shutdown()
        cls.srv.server_close()

    def ask(self, sid, judge):
        self.agent.cfg = dict(self.agent.cfg, llm_judge=judge)
        return self.agent.handle(sid, "u@example.org", self.Q)

    def test_judge_is_off_by_default_and_the_code_check_decides(self):
        before = Judge.judged
        r = self.ask("j0", False)
        self.assertEqual((r["mode"], r["checks"]), ("model", []))
        self.assertEqual(Judge.judged, before)

    def test_claim_rejected_by_the_judge_is_replaced_by_the_clause_sentence(self):
        Judge.ok = False
        try:
            r = self.ask("j1", True)
        finally:
            Judge.ok = True
        self.assertEqual(r["decision"], "answer")  # судья не превращает ответ в отказ и не решает, отвечать ли
        self.assertTrue(any("модель-судья" in c for c in r["checks"]))
        self.assertIn("«После подписания договора РП создаёт Смету в учётной системе", r["text"])
        self.assertTrue(any("не подтвердила 1" in s for s in r["trace"]))

    def test_claim_confirmed_by_the_judge_stays(self):
        r = self.ask("j2", True)
        self.assertEqual((r["mode"], r["checks"]), ("model", []))
        self.assertTrue(any("все верны" in s for s in r["trace"]))


class Clash(BaseHTTPRequestHandler):
    """Подставная модель: на проверку противоречия отвечает «есть» — с дословными выдержками или с выдуманными."""

    honest, checked = True, 0

    def do_POST(self):
        import re

        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        if body["response_format"]["json_schema"]["name"] == "conflict":
            Clash.checked += 1
            m = re.search(r"Пункт 1 \[.*?\]:\n(.+?)\n\nПункт 2 \[.*?\]:\n(.+)$", body["messages"][-1]["content"], re.S)
            q1, q2 = (m.group(1)[:60], m.group(2)[:60]) if Clash.honest else ("выдуманная фраза один", "и вторая тоже")
            out = {"conflict": True, "quote1": q1, "quote2": q2, "why": "разные условия старта работ"}
        else:
            out = {"claims": [], "lead": "", "answerable": False}
        data = json.dumps({"choices": [{"message": {"content": json.dumps(out, ensure_ascii=False)}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


@unittest.skipUnless(HAVE_DOCS, "положите регламенты .docx в data/regulations")
class ConflictBetweenClauses(unittest.TestCase):
    Q = "Можно ли начинать работы без подписанного договора в ДБРЦТ?"

    @classmethod
    def setUpClass(cls):
        cls.agent, cls.tmp = make_agent()
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Clash)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        os.environ["SVOD_LLM_URL"] = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        os.environ.pop("SVOD_LLM_URL", None)
        cls.srv.shutdown()
        cls.srv.server_close()

    def ask(self, sid, on):
        self.agent.cfg = dict(self.agent.cfg, llm_conflicts=on)
        return self.agent.handle(sid, "u@example.org", self.Q)

    def test_conflict_with_verbatim_quotes_turns_the_answer_into_a_letter(self):
        Clash.honest = True
        r = self.ask("k1", True)
        self.assertEqual(r["decision"], "escalated")
        self.assertIn("расходятся (разные условия старта работ)", r["text"])
        self.assertEqual(len(r["citations"]), 2)

    def test_conflict_with_invented_quotes_is_not_accepted(self):
        Clash.honest = False
        try:
            r = self.ask("k2", True)
        finally:
            Clash.honest = True
        self.assertEqual(r["decision"], "answer")
        self.assertTrue(any("не принимаю" in s for s in r["trace"]))

    def test_conflict_check_is_off_by_default(self):
        before = Clash.checked
        r = self.ask("k3", False)
        self.assertEqual((r["decision"], Clash.checked), ("answer", before))
