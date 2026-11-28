"""Ответ простым языком, ближайший пункт, составной вопрос, повтор модели, двухфазный ответ, приоритет разъяснения."""

import email
import json
import os
import threading
import unittest
from email import policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from helpers import HAVE_DOCS, make_agent
from svod import loop, report, verify
from svod.answers import PRIORITY
from svod.search import tokens


class Model(BaseHTTPRequestHandler):
    """Подставная модель. first — ответ на первый заход, second — на заход с замечаниями проверки."""

    first, second, calls = None, None, 0

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        Model.calls += 1
        retry = any(m["role"] == "assistant" for m in body["messages"])
        out = Model.second if retry and Model.second else Model.first
        data = json.dumps(
            {"choices": [{"message": {"content": json.dumps(out, ensure_ascii=False)}}], "model": "fake-1"}
        ).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


@unittest.skipUnless(HAVE_DOCS, "положите регламенты .docx в data/regulations")
class Stage8(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.agent, cls.tmp = make_agent()
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Model)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def ask(self, sid, text, user="user@example.org", **kw):
        return self.agent.handle(sid, user, text, **kw)

    # --- ответ простым языком без модели
    def test_short_line_is_made_only_of_the_clause_words(self):
        for q, word in (
            ("В ДБРЦТ в какой срок после подписания договора РП создаёт смету?", "3 рабочих дней"),
            ("Кто отвечает за закрытие проекта в учётных системах в Дирекции ИБ?", "отвечает РП"),
            ("Можно ли начинать работы без подписанного договора в ДБРЦТ?", "запрещены"),
        ):
            r = self.ask("a" + q[:12], q)
            self.assertEqual(r["decision"], "answer", q)
            self.assertIn("Коротко: ", r["text"], q)
            self.assertIn(word, r["short"], q)
            clause = self.agent.ix.by_id[r["citations"][0]["id"]]
            self.assertLessEqual(
                set(tokens(r["short"])), set(tokens(clause["text"])), q
            )  # ни одного слова сверх пункта
        r = self.ask("a-exc", "Можно ли начинать работы без подписанного договора в ДБРЦТ?")
        self.assertIn("Исключение", r["short"])  # правило не отрывается от исключения при нём
        self.assertIn(
            "Сокращения: РП — руководитель проекта",
            self.ask("a-ab", "Кто закрывает проект в учётных системах в ИБ?")["text"],
        )

    def test_parent_clause_goes_before_its_subclause(self):
        r = self.ask("p1", "Кто отвечает за закрытие проекта в учётных системах в Дирекции ИБ?")
        self.assertEqual(r["citations"][0]["id"], "IB-PROJECT#33.1")

    # --- серая зона
    def test_near_clause_is_shown_with_a_question_not_as_an_answer(self):
        q = "Что делать менеджеру по продаже решений в ИБ, если заказчик не решил покупать, а срок действия ставок истёк?"
        saved = self.agent.cfg
        self.agent.cfg = dict(saved, min_coverage=0.7, sure_coverage=0.9)  # ответом пункт не считается, ближайшим — да
        try:
            r = self.ask("n1", q)
            self.assertEqual((r["decision"], r["mode"]), ("clarify", "confirm"))
            self.assertIn("Точного ответа в регламентах не нашёл", r["text"])
            self.assertEqual(r["citations"][0]["id"], "IB-PRESALE#8.4")
            n = self.agent.db.one("select count(*) n from tickets")["n"]
            r = self.ask("n1", "1")
            self.assertEqual((r["decision"], r["mode"]), ("answer", "confirmed"))
            self.assertEqual(self.agent.db.one("select count(*) n from tickets")["n"], n)  # письма не было
            self.assertEqual(self.agent.db.one("select clause from hints")["clause"], "IB-PRESALE#8.4")
            self.ask("n2", q, user="b@example.org")
            self.assertEqual(
                self.ask("n2", "Нет — спросить службу качества", user="b@example.org")["decision"], "escalated"
            )
        finally:
            self.agent.cfg = saved
        # вопрос с чужим для регламентов словом ближайшего пункта не получает: сразу письмо
        self.assertEqual(
            self.ask("n3", "Как продлить пропуск подрядчику на объект заказчика?")["decision"], "escalated"
        )

    # --- составной вопрос
    def test_compound_question_is_answered_part_by_part(self):
        r = self.ask("c1", "Кто согласует смету в ИБ и можно ли перенести лицензию на другое юрлицо при реорганизации?")
        self.assertEqual((r["decision"], r["mode"]), ("answer", "multi"))
        self.assertEqual([p["decision"] for p in r["parts"]], ["answer", "escalated"])  # вторая часть ушла письмом одна
        self.assertTrue(r["ticket"])
        self.assertTrue(r["citations"][0]["id"].startswith("IB-PROJECT#11."))
        for q in (
            "Кто назначает ГИП в Дирекции ИБ и в какой срок?",
            "Кто отвечает за согласование и подписание договора в ТД?",
        ):
            self.assertNotEqual(self.ask("c2" + q[:9], q).get("mode"), "multi", q)  # одна мысль — не режем
        r = self.ask("c3", "Кто отвечает за закрытие проекта в учётных системах и кто согласует смету?")
        self.assertEqual(r["decision"], "clarify")  # подразделение спрашиваем один раз на весь вопрос
        self.assertEqual(self.ask("c3", "Дирекция ИБ")["mode"], "multi")

    def test_complex_project_names_two_units_in_the_clarification(self):
        self.assertEqual(
            self.ask("x1", "За сколько до подачи конкурса должен быть инициирован расчёт?")["decision"], "clarify"
        )
        r = self.ask("x1", "ДБРЦТ и техническая дирекция")
        self.assertEqual(r["decision"], "compare")
        self.assertEqual({c["unit"] for c in r["citations"]}, {"ДБРЦТ", "ТД"})

    # --- язык сотрудников
    def test_english_question_outline_and_form_abbreviation(self):
        r = self.ask("e1", "Who approves the estimate in IB?")
        self.assertTrue(r["citations"][0]["id"].startswith("IB-PROJECT#11.5"))
        r = self.ask("e2", "Can we start work without a signed contract in the Technical Directorate?")
        self.assertIn("запрещается", r["text"])
        r = self.ask("e3", "Какие этапы проекта в ДБРЦТ?")
        self.assertEqual(r["mode"], "outline")
        self.assertIn("23. Проведение ретроспективы", r["text"])
        self.assertIn("Акт о приёмке", self.ask("e4", "Что такое КС-2?")["text"])

    # --- проверка пересказа
    def test_new_checks_boosters_cut_condition_lost_exception(self):
        c = self.agent.ix.by_id["DBRCT-PROJECT#8.4"]
        rule = "Работы со стороны команды проекта без подписанного договора и согласованной сметы запрещены."
        claim = {"text": "Работы без договора всегда запрещены.", "quote": rule, "cite": [c["id"]]}
        self.assertTrue(any("усиление" in p for p in verify.check([claim], self.agent.ix.by_id, "ДБРЦТ")))
        self.assertTrue(verify.lost_exception([dict(claim, text="Работы без договора запрещены.")], c))
        both = [
            dict(
                claim,
                text="Работы без договора запрещены, исключение — гарантийное письмо заказчика и согласование директора направления.",
            )
        ]
        self.assertFalse(verify.lost_exception(both, c))
        d = self.agent.ix.by_id["DBRCT-PROJECT#2.4"]
        cut = "Бюджетная оценка не может использоваться для подачи в конкурс"
        self.assertIn("за исключением", verify.cut_condition(cut, d["text"]))
        self.assertEqual(report.proof(self.agent)["blocked"], report.proof(self.agent)["attacks"])
        # граница срока: «не менее чем за 3 рабочих дня» нельзя пересказать как «за 3 рабочих дня»
        q15 = "Заявка должна быть инициирована не менее чем за 3 рабочих дня до подачи предложения Заказчику."
        bad = {
            "text": "Заявку нужно инициировать за 3 рабочих дня до подачи предложения.",
            "quote": q15,
            "cite": ["DBRCT-PROJECT#1.5"],
        }
        good = dict(bad, text="Заявку нужно инициировать минимум за 3 рабочих дня до подачи предложения.")
        self.assertTrue(any("граница" in p for p in verify.check([bad], self.agent.ix.by_id, "ДБРЦТ")))
        self.assertEqual(verify.check([good], self.agent.ix.by_id, "ДБРЦТ"), [])

    def test_model_retry_fixes_the_answer_and_bad_claim_is_replaced(self):
        q, cid = "В ДБРЦТ в какой срок после подписания договора РП создаёт смету?", "DBRCT-PROJECT#10.2"
        quote = "После подписания договора РП создаёт Смету в учётной системе в течение 3 рабочих дней."
        good = {
            "text": "РП создаёт смету в течение 3 рабочих дней после подписания договора.",
            "quote": quote,
            "cite": [cid],
        }
        bad = dict(good, text="РП создаёт смету в течение 5 рабочих дней после подписания договора.")
        os.environ["SVOD_LLM_URL"] = self.url
        try:
            Model.first = {"claims": [bad], "lead": "В течение 5 рабочих дней.", "answerable": True}
            Model.second = {"claims": [good], "lead": "В течение 3 рабочих дней.", "answerable": True}
            r = self.ask("m1", q)
            self.assertEqual((r["mode"], r["checks"]), ("model", []))
            self.assertTrue(any("со второй попытки" in t for t in r["trace"]))
            # одно утверждение: оно само становится строкой «Коротко», без повтора пересказом
            self.assertIn("Коротко: РП создаёт смету в течение 3 рабочих дней после подписания договора.", r["text"])
            self.assertIn("Источник: [1]", r["text"])
            # модель не исправилась: неверное утверждение заменено дословным предложением, верное осталось
            Model.first = Model.second = {
                "claims": [good, bad],
                "lead": "В течение 5 рабочих дней.",
                "answerable": True,
            }
            r = self.ask("m2", q)
            self.assertEqual(r["mode"], "model")
            self.assertNotIn("5 рабочих", r["text"])  # ни в утверждении, ни в короткой фразе
            self.assertTrue(any("заменено дословным" in t for t in r["trace"]))
            # двухфазный ответ: сразу — словами пункта, затем — проверенный пересказ
            Model.first, Model.second = (
                {"claims": [good], "lead": "В течение 3 рабочих дней.", "answerable": True},
                None,
            )
            r = self.ask("m3", q, defer=True)
            self.assertEqual((r["mode"], r["refine"]), ("extract", True))
            done = self.agent.refine("m3", r["event"])
            self.assertEqual((done["ok"], done["mode"]), (True, "model"))
            self.assertEqual(self.agent.refine("m3", r["event"]), {"ok": False})  # задание одноразовое
            row = self.agent.db.one("select mode, answer from events where id=?", r["event"])
            self.assertEqual(
                (row["mode"], row["answer"]), ("model", done["text"])
            )  # журнал хранит то, что видит сотрудник
        finally:
            os.environ.pop("SVOD_LLM_URL", None)

    # --- практика и почта
    def test_quality_answer_supplements_the_clause(self):
        # Заказчик (встреча 27.11): ответ службы качества не отменяет регламент, а дополняет его
        q = "Можно ли согласовать смету задним числом в Дирекции ИБ?"
        r = self.ask("q1", q)
        loop.make_reply(
            self.agent.db, self.agent.cfg, r["ticket"], "Нельзя: смета согласуется до начала работ, см. п. 11.6."
        )
        loop.poll(self.agent.db, self.agent.cfg, self.agent.ix)
        r = self.ask("q2", q, user="b@example.org")
        self.assertEqual(r["decision"], "practice")
        self.assertLess(r["text"].index("Разъяснение службы качества"), r["text"].index("Текст пункта"))
        self.assertIn(PRIORITY, r["text"])
        self.assertNotIn("расходится с регламентом", r["text"])
        self.assertEqual(report.stats(self.agent.db, self.agent.ix)["practice_first"], 1)

    def test_quality_answer_contradicting_the_clause_is_flagged_to_everyone(self):
        # п. 11.6 ИБ запрещает начинать работы без согласованной сметы; ответ «можно» с этим пунктом расходится
        agent, tmp = make_agent()
        q = "Можно ли согласовать смету задним числом в Дирекции ИБ?"
        r = agent.handle("x1", "first@example.org", q)
        loop.make_reply(
            agent.db,
            agent.cfg,
            r["ticket"],
            "Можно начинать работы без согласованной сметы, если заказчик торопит, см. п. 11.6.",
        )
        loop.poll(agent.db, agent.cfg, agent.ix)
        raw = (tmp / "outbox" / f"{r['ticket']}-receipt.eml").read_bytes()
        receipt = email.message_from_bytes(raw, policy=policy.default).get_body().get_content()
        self.assertIn("расходится с регламентом", receipt)  # служба качества узнаёт о расхождении сразу
        self.assertTrue(any("расходится с регламентом" in x for x in agent.db.pop_notices("x1")))
        r = agent.handle("x2", "second@example.org", q)
        self.assertEqual(r["decision"], "practice")
        self.assertIn("Внимание: разъяснение расходится с регламентом", r["text"])
        self.assertIn("Пока регламент не изменён, действует его текст", r["text"])
        # первым — пункт как действующее правило, разъяснение — следом
        self.assertTrue(r["text"].startswith("Действует пункт регламента"), r["text"][:80])
        self.assertLess(r["text"].index("Действует пункт"), r["text"].index("Разъяснение службы качества"))

    def test_expert_question_reaches_the_employee_and_tagged_answer_skips_quarantine(self):
        db, cfg, ix = self.agent.db, self.agent.cfg, self.agent.ix
        r = self.ask("k1", "Можно ли оплатить такси за счёт проекта?")
        loop.make_reply(db, cfg, r["ticket"], "О каком проекте речь?")
        self.assertIn("промежуточный", loop.poll(db, cfg, ix)[-1][1])
        self.assertIn("О каком проекте речь?", " ".join(db.pop_notices("k1")))
        loop.make_reply(db, cfg, r["ticket"], "Да. #ответ")
        self.assertEqual(loop.poll(db, cfg, ix)[-1][1], "сохранено как разъяснение")
        self.assertEqual(db.one("select answer from notes where ticket=?", r["ticket"])["answer"], "Да.")
        self.assertTrue(
            db.one("select verdict from mail_log where ticket=?", r["ticket"])
        )  # вердикт виден на странице почты

    def test_overdue_question_gets_one_reminder(self):
        agent, tmp = make_agent()
        r = agent.handle("o1", "user@example.org", "Как продлить пропуск подрядчику на объект заказчика?")
        agent.db.q("update tickets set ts=ts-? where id=?", 72 * 3600, r["ticket"])
        self.assertEqual(loop.remind(agent.db, agent.cfg, agent.ix), [r["ticket"]])
        self.assertEqual(loop.remind(agent.db, agent.cfg, agent.ix), [])
        self.assertTrue((tmp / "outbox" / f"{r['ticket']}-reminder.eml").exists())
        self.assertIn(r["ticket"], loop.digest(agent.db, agent.cfg, agent.ix))

    # --- хранилище под нагрузкой
    def test_store_reads_are_safe_under_concurrent_writes(self):
        db, bad = self.agent.db, []

        def work(i):
            for k in range(40):
                db.notify(f"race-{i}", f"n{k}")
                if db.one("select count(*) n from notices") is None:
                    bad.append(i)

        threads = [threading.Thread(target=work, args=(i,)) for i in range(24)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(bad, [])


if __name__ == "__main__":
    unittest.main()
