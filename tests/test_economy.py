"""Экономика модели: кэш проверенных пересказов, журнал токенов на реплику, стоимость на вкладке «Аналитика»."""

import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from helpers import HAVE_DOCS, make_agent
from svod import llm, report

Q = "В ДБРЦТ в какой срок после подписания договора РП создаёт смету?"
CID = "DBRCT-PROJECT#10.2"
GOOD = {
    "claims": [
        {
            "text": "РП создаёт смету в течение 3 рабочих дней после подписания договора.",
            "quote": "После подписания договора РП создаёт Смету в учётной системе в течение 3 рабочих дней.",
            "cite": [CID],
        }
    ],
    "lead": "В течение 3 рабочих дней.",
    "answerable": True,
}


class Model(BaseHTTPRequestHandler):
    out, calls = GOOD, 0

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        Model.calls += 1
        data = json.dumps(
            {
                "choices": [{"message": {"content": json.dumps(Model.out, ensure_ascii=False)}}],
                "model": "fake-1",
                "usage": {"prompt_tokens": 500, "completion_tokens": 100},
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


class Slow(Model):
    """Модель, которая держит слот, пока тест не отпустит её."""

    entered, gate = threading.Event(), threading.Event()

    def do_POST(self):
        Slow.entered.set()
        Slow.gate.wait(10)
        super().do_POST()


@unittest.skipUnless(HAVE_DOCS, "положите регламенты .docx в data/regulations")
class Economy(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.agent, cls.tmp = make_agent()
        cls.agent.cfg = dict(cls.agent.cfg, retell_cache=True)
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Model)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        os.environ["SVOD_LLM_URL"] = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        os.environ.pop("SVOD_LLM_URL", None)
        os.environ.pop("SVOD_LLM_MODEL", None)
        cls.srv.shutdown()

    def ask(self, sid, text=Q):
        return self.agent.handle(sid, "user@example.org", text)

    def test_repeated_question_gets_the_checked_retelling_without_a_model_call(self):
        self.agent.db.q("delete from retells")
        Model.out, before = GOOD, Model.calls
        a = self.ask("c1")
        self.assertEqual((a["mode"], a["checks"]), ("model", []))
        self.assertEqual(Model.calls, before + 1)
        # регистр и знаки препинания на ключ кэша не влияют
        b = self.ask("c2", "в ДБРЦТ в какой срок после подписания договора РП создаёт смету")
        self.assertEqual(Model.calls, before + 1)  # модель не вызывалась
        self.assertEqual((b["mode"], b["text"]), ("model", a["text"]))
        self.assertTrue(any("из кэша" in s for s in b["trace"]))
        spent = json.loads(self.agent.db.one("select llm from events where id=?", b["event"])["llm"])
        self.assertEqual((spent["calls"], spent["cached"]), (0, 1))
        # под ответом в чате — расход модели: первый ответ стоил токенов и рублей, повтор из кэша — нет
        self.assertEqual((a["spent"]["calls"], a["spent"]["tokens"]), (1, 600))
        self.assertGreater(a["spent"]["rub"], 0)
        self.assertEqual((b["spent"]["tokens"], b["spent"]["rub"]), (0, 0))

    def test_answer_marked_wrong_is_not_served_from_the_cache_again(self):
        self.agent.db.q("delete from retells")
        Model.out, before = GOOD, Model.calls
        a = self.ask("w1")
        self.agent.forget_retell(a["event"])  # служба качества: «неверно»
        self.ask("w2")
        self.assertEqual(Model.calls, before + 2)

    def test_another_model_does_not_reuse_retellings_of_the_previous_one(self):
        self.agent.db.q("delete from retells")
        Model.out, before = GOOD, Model.calls
        self.ask("m1")
        os.environ["SVOD_LLM_MODEL"] = "other-model"
        try:
            self.ask("m2")
        finally:
            os.environ.pop("SVOD_LLM_MODEL", None)
        self.assertEqual(Model.calls, before + 2)

    def test_retelling_that_failed_the_check_is_not_cached(self):
        self.agent.db.q("delete from retells")
        bad = json.loads(json.dumps(GOOD))
        bad["claims"][0]["text"] = "РП создаёт смету в течение 5 рабочих дней после подписания договора."
        Model.out = bad
        try:
            self.ask("b1")
        finally:
            Model.out = GOOD
        self.assertEqual(self.agent.db.one("select count(*) n from retells")["n"], 0)

    def test_full_queue_to_the_model_answers_with_clause_words_instead_of_waiting(self):
        self.agent.db.q("delete from retells")
        slow = ThreadingHTTPServer(("127.0.0.1", 0), Slow)
        threading.Thread(target=slow.serve_forever, daemon=True).start()
        url, skipped = os.environ["SVOD_LLM_URL"], llm.GEN["skipped"]
        os.environ.update(
            SVOD_LLM_URL=f"http://127.0.0.1:{slow.server_address[1]}", SVOD_LLM_SLOTS="1", SVOD_LLM_MAX_WAITERS="0"
        )
        Slow.entered.clear()
        Slow.gate.clear()
        done = {}
        first = threading.Thread(target=lambda: done.setdefault("a", self.ask("g1")))
        try:
            first.start()
            self.assertTrue(Slow.entered.wait(5))  # первый вопрос занял единственный слот
            b = self.ask("g2")
            self.assertEqual((b["decision"], b["mode"]), ("answer", "extract"))  # ответ есть, словами пункта
            self.assertTrue(any("очередь полна" in s for s in b["trace"]))
            self.assertEqual(llm.GEN["skipped"], skipped + 1)
        finally:
            Slow.gate.set()
            first.join(10)
            os.environ["SVOD_LLM_URL"] = url
            os.environ.pop("SVOD_LLM_SLOTS", None)
            os.environ.pop("SVOD_LLM_MAX_WAITERS", None)
            slow.shutdown()
            slow.server_close()
        self.assertEqual(done["a"]["mode"], "model")  # тот, кто занял слот, получил пересказ
        self.assertEqual(llm.GEN["busy"], 0)

    def test_cost_block_counts_tokens_per_question_and_month_in_rubles(self):
        self.agent.db.q("delete from retells")
        Model.out = GOOD
        self.ask("p1")
        self.ask("p2", "Кто согласует смету в Дирекции ИБ?")
        c = report.cost(self.agent.db, self.agent.cfg)
        self.assertGreater(c["calls"], 0)
        self.assertGreater(c["tokens_per_question"], 0)
        self.assertGreater(c["rub_per_question"], 0)
        self.assertEqual([m["per_day"] for m in c["month"]], [100, 120, 200])
        self.assertEqual(c["month"][0]["questions"], 100 * c["working_days"])
        self.assertLess(c["without_model_share"], 1)
        self.assertGreaterEqual(llm.USAGE["cache_hits"], 0)
