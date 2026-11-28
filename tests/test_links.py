"""Связи пунктов: ссылка пункта на другой пункт и реестр связей службы качества — в блоке «Учтите также»."""

import unittest

from helpers import HAVE_DOCS, make_agent
from svod.search import RE_PART, RE_XREF


class References(unittest.TestCase):
    def test_sentence_does_not_end_after_the_clause_abbreviation(self):
        parts = RE_PART.split(
            "РП вкладывает документы, перечисленные в п. 11.4. Координатор проверяет их (см. раздел 6)."
        )
        self.assertEqual(parts[0], "РП вкладывает документы, перечисленные в п. 11.4.")

    def test_reference_finds_clause_and_section_numbers(self):
        found = [m.group(1) for m in RE_XREF.finditer("перечисленные в п. 11.4, описанные в п.1.6. (см. раздел 6)")]
        self.assertEqual(found, ["11.4", "1.6", "6"])


@unittest.skipUnless(HAVE_DOCS, "положите регламенты .docx в data/regulations")
class LinkedClauses(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.agent, cls.tmp = make_agent()

    def ask(self, sid, text):
        return self.agent.handle(sid, "user@example.org", text)

    def test_excerpt_keeps_the_number_of_the_referenced_clause(self):
        r = self.ask("x1", "Какие документы РП должен вложить в смету до начала работ в ИБ?")
        self.assertEqual(r["citations"][0]["id"], "IB-PROJECT#12.3")
        self.assertIn("перечисленные в п. 11.4", r["text"])

    def test_answer_shows_the_clause_it_refers_to_from_the_beginning(self):
        r = self.ask("x2", "Какие документы РП должен вложить в смету до начала работ в ИБ?")
        also = r["text"].split("Учтите также:", 1)[1]
        self.assertIn("п. 11.4 (на него ссылается п. 12.3)", also)
        self.assertIn("скан договора", also)  # перечень документов, а не одно предложение о рамочном договоре

    def test_quality_service_link_registry_adds_the_related_clause(self):
        saved = self.agent.cfg
        self.agent.cfg = dict(saved, links={"DBRCT-PROJECT#8.4": ["DBRCT-PROJECT#8.6"]})
        try:
            r = self.ask("x3", "Можно ли начинать работы без подписанного договора в ДБРЦТ?")
        finally:
            self.agent.cfg = saved
        self.assertEqual(r["citations"][0]["id"], "DBRCT-PROJECT#8.4")
        self.assertIn("п. 8.6 (связан с п. 8.4 по реестру службы качества)", r["text"])
