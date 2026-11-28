"""Вопрос по-английски и на жаргоне: словарь службы качества переводит его в слова регламентов, без модели."""

import unittest

from helpers import HAVE_DOCS, make_agent


@unittest.skipUnless(HAVE_DOCS, "положите регламенты .docx в data/regulations")
class EnglishAndJargon(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.agent, cls.tmp = make_agent()

    def first(self, sid, text):
        r = self.agent.handle(sid, "user@example.org", text)
        return r["decision"], (r["citations"] or [{}])[0].get("id")

    def test_english_question_with_directorate_name_gets_the_clause(self):
        for i, (q, cid) in enumerate(
            (
                ("Who approves the cost estimate in the information security directorate?", "IB-PROJECT#11.5"),
                ("Who pays the subcontractor in the technical directorate?", "TD-PROJECT#23.3"),
                ("Who chooses the subcontractor at the presale stage in TD?", "TD-PROJECT#2.11"),
                ("Can a subcontractor get access to the project website in IB?", "IB-PROJECT#4.3"),
            )
        ):
            self.assertEqual(self.first(f"e{i}", q), ("answer", cid), q)

    def test_office_jargon_for_approval_and_directorate(self):
        self.assertEqual(self.first("j1", "Кто апрувит смету в инфобезе?"), ("answer", "IB-PROJECT#11.5"))
        self.assertEqual(
            self.first("j2", "Кто отвечает за согласование бизнес-кейса в техдире?"), ("answer", "TD-PROJECT#5.1")
        )
