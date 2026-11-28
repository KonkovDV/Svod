"""Учебный комплект: политика работает на любых регламентах, а не только на документах задачи.

Тест не требует регламентов заказчика: два синтетических документа создаются на лету (scripts/make_demo.py).
"""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import make_demo

import svod
from svod import loop
from svod.agent import Agent
from svod.ingest import ingest
from svod.store import Store


class DemoCorpus(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        loop.VAR = cls.tmp
        reg = make_demo.make(cls.tmp / "docs")
        data, missing = ingest(cls.tmp / "docs", reg, cls.tmp / "index.json")
        assert not missing, missing
        cfg = dict(svod.cfg(), max_tickets_per_hour=10**6, max_questions_per_minute=10**6, conflicts=[])
        cls.agent = Agent(svod.build_index(data, cfg), Store(str(cls.tmp / "d.db")), cfg, reg)

    def ask(self, sid, text):
        return self.agent.handle(sid, "user@example.org", text)

    def test_different_rules_require_the_unit(self):
        r = self.ask("d1", "За сколько до даты поставки должна быть подана заявка на закупку?")
        self.assertEqual(r["decision"], "clarify")
        r = self.ask("d1", "Отдел эксплуатации")
        self.assertEqual(r["decision"], "answer")
        self.assertIn("2 недели", r["text"])
        self.assertTrue(all(c["unit"] == "ЭКСП" for c in r["citations"]))

    def test_named_unit_answer_and_exception(self):
        r = self.ask("d2", "Можно ли закупать без согласованной заявки в отделе снабжения?")
        self.assertEqual(r["decision"], "answer")
        self.assertIn("Исключение", r["text"])
        self.assertEqual(r["citations"][0]["id"], "SUPPLY#1.3")

    def test_no_answer_goes_to_quality_service(self):
        r = self.ask("d3", "Можно ли оплатить закупку криптовалютой в отделе снабжения?")
        self.assertEqual(r["decision"], "escalated")
        self.assertTrue((self.tmp / "outbox" / f"{r['ticket']}.eml").exists())


if __name__ == "__main__":
    unittest.main()
