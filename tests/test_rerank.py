"""Реранкер меняет только порядок пунктов, уже допущенных политикой, и не перебивает опору ответа нужного типа."""

import unittest

from helpers import HAVE_DOCS, make_agent


class Prefer:
    """Подставной реранкер: выше всех — пункты, в тексте которых есть заданная фраза."""

    name = "prefer"

    def __init__(self, phrase):
        self.phrase, self.calls = phrase, 0

    def score(self, query, texts):
        self.calls += 1
        return [1.0 if self.phrase in t else 0.0 for t in texts]


@unittest.skipUnless(HAVE_DOCS, "положите регламенты .docx в data/regulations")
class Rerank(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.agent, cls.tmp = make_agent()

    def tearDown(self):
        self.agent.rr = None

    def ask(self, sid, text):
        r = self.agent.handle(sid, "user@example.org", text)
        return r["decision"], (r["citations"] or [{}])[0].get("id"), r["trace"]

    def test_reranker_moves_the_closer_clause_first(self):
        # red team G01: по словам первым был п. 24.4 («после выполнения всех условий…»), а условия перечислены в п. 24.3
        q = "Какие условия закрытия проекта в техдирекции?"
        self.assertEqual(self.ask("r0", q)[1], "TD-PROJECT#24.4")
        self.agent.rr = Prefer("Условиями для закрытия проекта")
        decision, cid, trace = self.ask("r1", q)
        self.assertEqual((decision, cid), ("answer", "TD-PROJECT#24.3"))
        self.assertTrue(any(s.startswith("Реранкер: п. 24.3") for s in trace))

    def test_clause_naming_the_doer_stays_above_a_closer_clause_without_one(self):
        # «Кто согласует смету?»: п. 11.5 называет исполнителя (SS); реранкер не поднимает пункт без исполнителя
        self.agent.rr = Prefer("Смет")
        self.assertEqual(self.ask("r2", "Кто согласует смету в Дирекции ИБ?")[:2], ("answer", "IB-PROJECT#11.5"))

    def test_reranker_does_not_turn_a_letter_into_an_answer(self):
        self.agent.rr = Prefer("")  # всё одинаково близко
        decision, _, _ = self.ask("r3", "Можно ли перенести лицензию на другое юрлицо при реорганизации?")
        self.assertEqual(decision, "escalated")
