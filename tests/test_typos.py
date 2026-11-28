"""Опечатки в вопросе: исправление по словарю самих регламентов, без внешнего словаря и без модели."""

import unittest

from helpers import HAVE_DOCS, make_agent
from svod.search import one_edit, typo_like


class TypoModel(unittest.TestCase):
    def test_one_edit_covers_substitution_gap_extra_letter_and_swap(self):
        self.assertTrue(one_edit("смнету", "смету"))
        self.assertTrue(one_edit("догвора", "договора"))
        self.assertTrue(one_edit("сагласует", "согласует"))
        self.assertTrue(one_edit("назанчает", "назначает"))
        self.assertFalse(one_edit("смета", "смета"))
        self.assertFalse(one_edit("проджект", "проект"))

    def test_only_keyboard_neighbours_and_sound_errors_count_as_typos(self):
        self.assertTrue(typo_like("подаси", "подачи"))  # «с» рядом с «ч»
        self.assertTrue(typo_like("праекта", "проекта"))  # безударная гласная
        self.assertTrue(typo_like("сметты", "сметы"))  # повтор буквы
        self.assertFalse(typo_like("висит", "видит"))  # «с» и «д» далеко: это другое слово
        self.assertFalse(typo_like("тогда", "когда"))
        self.assertFalse(typo_like("сдавать", "давать"))


@unittest.skipUnless(HAVE_DOCS, "положите регламенты .docx в data/regulations")
class TyposInQuestions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.agent, cls.tmp = make_agent()

    def ask(self, sid, text):
        r = self.agent.handle(sid, "user@example.org", text)
        return r, (r["citations"] or [{}])[0].get("id")

    def test_question_with_a_typo_gets_the_same_clause_as_without_it(self):
        for clean, typo in (
            ("Кто согласует смету в Дирекции ИБ?", "Кто согласует смнету в Дирекции ИБ?"),
            ("Кто согласует смету в Дирекции ИБ?", "Кто сагласует смету в Дирекции ИБ?"),
            (
                "Можно ли начинать работы без подписанного договора в ДБРЦТ?",
                "Можно ли начинать работы без подписанного догвора в ДБРЦТ?",
            ),
            (  # короткое слово: только перестановка соседних букв
                "В какой срок после подписания договора РП создаёт смету в ДБРЦТ?",
                "В какой сорк после подписания договора РП создаёт смету в ДБРЦТ?",
            ),
        ):
            a, ca = self.ask("c-" + typo, clean)
            b, cb = self.ask("t-" + typo, typo)
            self.assertEqual(a["decision"], "answer")
            self.assertEqual((b["decision"], cb), (a["decision"], ca), b["text"])

    def test_employee_sees_which_word_was_corrected(self):
        r, _ = self.ask("v1", "Кто согласует смнету в Дирекции ИБ?")
        self.assertIn("Исправил опечатку: «смнету» → «смету»", r["text"])
        self.assertTrue(any("Опечатки исправил" in s for s in r["trace"]))

    def test_real_words_absent_from_regulations_are_not_corrected(self):
        ix = self.agent.ix
        for q in (
            "Что делать, если ключ не пришёл, а оплата прошла?",
            "Сколько раз первая линия звонит SS, если заявка висит без обновления?",
            "Заказчик не подписал УПД, что тогда?",
            "Сабу можно выходить на работы до подписания договора?",
            "Как сдавать работы заказчику?",
        ):
            self.assertEqual(ix.typos(q), [], q)

    def test_unknown_subject_with_a_typo_still_goes_to_quality_service(self):
        # «командировка» в регламентах не встречается; опечатка не должна склеить её с «командой»
        for q in ("Как оформить командировку на выходные?", "Как оформить командирровку на выходные?"):
            r, _ = self.ask("k-" + q, q)
            self.assertNotEqual(r["decision"], "answer", r["text"])

    def test_spelling_can_be_switched_off_in_settings(self):
        ix = self.agent.ix
        ix.spell_on = False
        try:
            self.assertEqual(ix.typos("Кто согласует смнету в Дирекции ИБ?"), [])
        finally:
            ix.spell_on = True
