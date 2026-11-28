"""Страница проекта и презентация: собраны из текущих данных и показывают то, что агент делает на самом деле."""

import json
import re
import sys
import unittest
from pathlib import Path

PAGE, DECK = Path("docs/index.html"), Path("docs/deck/index.html")
sys.path.insert(0, str(Path("scripts").resolve()))


def blob(page):
    raw = re.search(r'<script id="svod-data" type="application/json">(.*?)</script>', page, re.S).group(1)
    return json.loads(raw)


@unittest.skipUnless(PAGE.exists(), "соберите страницу: make page")
class ProjectPage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import pagelib

        cls.lib, cls.html = pagelib, PAGE.read_text("utf-8")
        cls.data, cls.ev = blob(cls.html), pagelib.evidence()
        cls.files = {"страница": cls.html}
        if DECK.exists():
            cls.files["презентация"] = DECK.read_text("utf-8")

    def decisions(self, n):
        return [e["decision"] for e in self.data["scenarios"][n]["events"] if e["type"] == "agent"]

    def test_three_cases_of_the_task_are_recorded_as_the_agent_answers(self):
        self.assertEqual(self.decisions(0)[0], "answer")  # случай 1: ответ есть
        self.assertEqual(self.decisions(1)[:2], ["clarify", "answer"])  # случай 2: правила разные
        self.assertEqual(self.decisions(2), ["escalated", "practice"])  # случай 3: письмо и повторное использование
        mail = [
            e.get("verdict") for e in self.data["scenarios"][2]["events"] if e["type"] == "mail" and e.get("verdict")
        ]
        self.assertEqual(mail[-1], "сохранено как разъяснение")
        self.assertEqual(len(mail), 4)  # три письма агент ответом не посчитал, четвёртое сохранил

    def test_numbers_on_the_page_match_the_evaluation_files(self):
        study = json.loads(Path("docs/eval/study_hybrid.json").read_text("utf-8"))["абляция"]
        page = {r["name"].lower(): r for r in self.data["ablation"]}
        for name, row in study.items():
            self.assertEqual(
                (page[name.lower()]["danger"], page[name.lower()]["ok"]), (row["опасных"], row["верно"]), name
            )
        rag = self.data["baseline"][0]
        want = tuple(self.ev[k] for k in ("rag_danger", "rag_refused_ok", "rag_no_final"))
        self.assertEqual((rag["bad"], rag["ok"], rag["none"]), want)
        self.assertEqual(rag["bad"] + rag["ok"] + rag["none"] + rag["misc"], self.ev["rag_n"])

    def test_every_number_comes_from_evidence(self):
        for name, page in self.files.items():
            self.assertNotIn("{{ev", page, name)  # незаполненных меток не осталось
            found = re.findall(r'<span data-ev="([a-z0-9_]+)"(?: data-f="([a-z0-9]+)")?>([^<]*)</span>', page)
            self.assertGreater(len(found), 10, name)
            for key, kind, shown in found:
                self.assertEqual(shown, self.lib.fmt(self.ev[key], kind), f"{name}: {key}")

    def test_pages_are_self_contained_and_keep_the_wording_rules(self):
        for name, page in self.files.items():
            self.assertEqual(self.lib.external_resources(page), [], name)  # открываются с диска и в закрытом контуре
            self.assertEqual(self.lib.banned_in(self.lib.visible_text(page)), [], name)
            self.assertIn("data:font/woff2;base64,", page, name)

    def test_checklist_is_built_from_the_requirements_table(self):
        rows = self.lib.md_table("docs/TZ_COMPLIANCE.md")
        self.assertEqual(len(re.findall(r'<details class="req"', self.html)), len(rows))
        tests = "\n".join(p.read_text("utf-8") for p in Path("tests").glob("test_*.py"))
        for r in rows:
            self.assertTrue(r["Где проверить"].strip(" —-"), r["№"])  # у каждой строки есть место проверки
            for name in re.findall(r"::(test_\w+)", r["Где проверить"]):
                self.assertIn(f"def {name}(", tests, f"строка {r['№']}: теста {name} нет")

    @unittest.skipUnless(DECK.exists(), "соберите презентацию: make deck")
    def test_deck_has_twelve_slides_and_recorded_mail_thread(self):
        deck = self.files["презентация"]
        self.assertEqual(len(re.findall(r'<section class="s[" ]', deck)), 17)
        data = blob(deck)
        self.assertEqual(len(data["letters"]), 5)
        self.assertIn("сохранено", data["letters"][data["final_letter"]]["verdict"])


if __name__ == "__main__":
    unittest.main()
