"""Числовое условие пункта и величина из вопроса: сравнивает код, ответ остаётся ответом по пункту."""

import unittest

from helpers import HAVE_DOCS, make_agent
from svod import rules


class Parsing(unittest.TestCase):
    def test_quantity_keeps_number_unit_and_working_days(self):
        self.assertEqual(rules.quantities("SS не отвечает 3 рабочих дня"), [(3.0, "дн", "рабоч")])
        self.assertEqual(rules.quantities("заявка висит три рабочих дня"), [(3, "дн", "рабоч")])
        self.assertEqual(rules.quantities("проект — 35% поставки"), [(35.0, "%", None)])

    def test_condition_reads_negation_as_the_opposite_bound(self):
        got = rules.conditions("не обновлялась более 1 рабочего дня, но не более 3 рабочих дней")
        self.assertEqual([(c[0], c[1]) for c in got], [(">", 1.0), ("<=", 3.0)])
        self.assertEqual(rules.conditions("составляет не более 30% стоимости")[0][:3], ("<=", 30.0, "%"))
        self.assertEqual(rules.conditions("не менее чем за 3 рабочих дня до подачи")[0][:2], (">=", 3.0))


@unittest.skipUnless(HAVE_DOCS, "положите регламенты .docx в data/regulations")
class YourCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.agent, cls.tmp = make_agent()

    def ask(self, sid, text):
        r = self.agent.handle(sid, "user@example.org", text)
        return r, (r["citations"] or [{}])[0].get("id")

    def test_condition_not_met_is_said_and_the_clause_stays_the_answer(self):
        r, cid = self.ask("c1", "SS не отвечает 3 рабочих дня. Карточку проекта в ИБ переведут в статус «Отклонён»?")
        self.assertEqual((r["decision"], cid), ("answer", "IB-PROJECT#2.3"))
        self.assertIn("условие пункта «более 5 рабочих дней» не выполняется", r["text"])
        r, _ = self.ask("c2", "SS не отвечает 6 рабочих дней. Карточку проекта в ИБ переведут в статус «Отклонён»?")
        self.assertIn("условие пункта «более 5 рабочих дней» выполняется", r["text"])

    def test_branch_with_the_matching_bound_is_named(self):
        r, cid = self.ask(
            "c3",
            "Заявка в статусе «Жду доп. инфо от автора заявки» не обновлялась 2 рабочих дня. "
            "Что делает сотрудник 1 линии в пресейле ИБ?",
        )
        self.assertEqual(cid, "IB-PRESALE#6.9")
        self.assertIn("подходит условие «более 1 рабочего дня и не более 3 рабочих дней»", r["text"])

    def test_bound_in_the_question_is_not_compared_as_a_value(self):
        # «более 5 рабочих дней» в вопросе — та же граница, что в пункте; «при 5 днях условие не выполняется» сбивало бы
        r, cid = self.ask("c5", "Что будет с карточкой проекта в ИБ, если SS не отвечает более 5 рабочих дней?")
        self.assertEqual(cid, "IB-PROJECT#2.3")
        self.assertNotIn("Проверка условия", r["text"])

    def test_calendar_days_are_not_compared_with_working_days(self):
        r, _ = self.ask("c4", "SS не отвечает 7 дней. Карточку проекта в ИБ переведут в статус «Отклонён»?")
        self.assertIn("сравнить нельзя, пересчитайте в рабочие дни", r["text"])
        self.assertNotIn("выполняется", r["text"])
