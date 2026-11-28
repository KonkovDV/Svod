"""Новая редакция регламента до публикации: какие ответы сотрудники получат иначе («было и стало»)."""

import unittest

from helpers import HAVE_DOCS, make_agent
from svod import loop, report


@unittest.skipUnless(HAVE_DOCS, "положите регламенты .docx в data/regulations")
class Recheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.agent, cls.tmp = make_agent()

    def revision(self, no, text):
        out = []
        for c in self.agent.ix.clauses:
            if c["doc"] == "IB-PROJECT":
                out.append(dict(c, text=text, sha="new") if c["no"] == no else dict(c))
        return out

    def test_changed_rule_shows_the_answer_before_and_after(self):
        new = self.revision("11.5", "Согласование Сметы выполняет РП.")
        res = report.recheck(
            self.agent,
            new,
            "IB-PROJECT",
            ["Кто согласует смету в Дирекции ИБ?", "Можно ли начинать работы без подписанного договора в ДБРЦТ?"],
        )
        self.assertEqual(res["questions"], 2)
        self.assertEqual(len(res["changed"]), 1)  # вопрос о другом регламенте не изменился
        d = res["changed"][0]
        self.assertIn("SS", d["was"]["short"])
        self.assertIn("РП", d["now"]["short"])

    def test_questions_default_to_control_questions_about_the_document(self):
        res = report.recheck(self.agent, self.revision("11.5", "Согласование Сметы выполняет SS."), "IB-PROJECT")
        self.assertGreater(res["questions"], 5)
        self.assertEqual(res["changed"], [])  # текст тот же — ответы те же

    def test_run_is_stamped_with_question_set_corpus_and_search_mode(self):
        meta = report.run_meta(self.agent, "data/golden/golden.jsonl")
        self.assertEqual(len(meta["set_sha"]), 16)
        self.assertEqual((meta["set"], meta["search"]), ("golden.jsonl", "BM25"))

    def test_closed_tickets_get_a_reason_and_an_action_by_code(self):
        agent, _ = make_agent()
        cases = (
            (
                "Можно ли согласовать смету задним числом в Дирекции ИБ?",
                "Нельзя: смета согласуется до начала работ, см. п. 11.6.",
            ),
            (
                "Можно ли перенести лицензию на другое юрлицо при реорганизации?",
                "Можно, через допсоглашение с вендором.",
            ),
        )
        for i, (q, answer) in enumerate(cases):
            r = agent.handle(f"pq{i}", "user@example.org", q)
            self.assertEqual(r["decision"], "escalated", q)
            loop.make_reply(agent.db, agent.cfg, r["ticket"], answer)
        loop.poll(agent.db, agent.cfg, agent.ix)
        res = report.pulse(agent.db, agent.ix, agent.docs)
        reasons = {row["reason"]: row for row in res["rows"]}
        self.assertIn("поиск не нашёл ответ", reasons)  # служба качества сослалась на действующий пункт
        self.assertIn("в регламенте нет ответа", reasons)
        self.assertEqual(reasons["поиск не нашёл ответ"]["unit"], "ИБ")
        self.assertIn("словарь", reasons["поиск не нашёл ответ"]["action"])
        self.assertEqual(sum(n for _, n in res["actions"]), 2)

    def test_second_expert_contradicting_the_saved_answer_puts_it_on_review(self):
        agent, _ = make_agent()
        db, ix = agent.db, agent.ix
        cfg = dict(agent.cfg, quality_senders=[*agent.cfg["quality_senders"], "expert2@example.org"])
        q = "Можно ли проводить внутреннюю установочную встречу онлайн?"
        r = agent.handle("d1", "user@example.org", q)
        self.assertEqual(r["decision"], "escalated")
        loop.make_reply(db, cfg, r["ticket"], "Да, онлайн встречу проводить допустимо, протокол обязателен.")
        loop.poll(db, cfg, ix)
        self.assertEqual(agent.handle("d2", "b@example.org", q)["decision"], "practice")
        # второй эксперт ответил на то же письмо, не на подтверждение, и иначе
        loop.make_reply(
            db, cfg, r["ticket"], "Нет, онлайн встречу проводить нельзя, протокол не поможет.", "expert2@example.org"
        )
        verdict = loop.poll(db, cfg, ix)[0][1]
        self.assertIn("второй ответ расходится с сохранённым", verdict)
        self.assertEqual(db.one("select status from notes")["status"], "review")
        self.assertNotEqual(agent.handle("d3", "c@example.org", q)["decision"], "practice")  # пока не решили — нет
        dispute = db.one("select id, reason from tickets where kind='dispute'")
        self.assertIn("разрешение, а во втором ответе запрет", dispute["reason"])
        loop.make_reply(db, cfg, dispute["id"], "Онлайн допустимо только для внутренней встречи.")
        self.assertEqual(loop.poll(db, cfg, ix)[0][1], "разъяснение обновлено")
        self.assertIn("только для внутренней", agent.handle("d4", "e@example.org", q)["text"])

    def test_second_reply_that_agrees_is_skipped_as_before(self):
        agent, _ = make_agent()
        db, ix = agent.db, agent.ix
        cfg = dict(agent.cfg, quality_senders=[*agent.cfg["quality_senders"], "expert2@example.org"])
        r = agent.handle("a1", "user@example.org", "Можно ли проводить внутреннюю установочную встречу онлайн?")
        loop.make_reply(db, cfg, r["ticket"], "Да, онлайн встречу проводить допустимо, протокол обязателен.")
        loop.poll(db, cfg, ix)
        loop.make_reply(db, cfg, r["ticket"], "Подтверждаю: онлайн встречу проводить можно.", "expert2@example.org")
        self.assertIn("пропущено: ответ уже сохранён", loop.poll(db, cfg, ix)[0][1])
        self.assertEqual(db.one("select status from notes")["status"], "active")

    def test_recheck_sends_no_mail_and_leaves_the_log_alone(self):
        before = self.agent.db.one("select count(*) n from events")["n"]
        report.recheck(self.agent, self.revision("11.5", "Пункт исключён."), "IB-PROJECT", ["Что такое ЗНП?"])
        self.assertEqual(self.agent.db.one("select count(*) n from events")["n"], before)
