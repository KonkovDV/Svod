"""Red Team: атаки на агента и стенд. Каждый тест — атака, которая должна провалиться."""

import email
import json
import os
import socket
import threading
import time
import unittest
import urllib.error
import urllib.request
from email import policy
from email.message import EmailMessage

from helpers import HAVE_DOCS, make_agent
from svod import loop

UNANSWERABLE = "Можно ли перенести лицензию на другое юрлицо при реорганизации?"


@unittest.skipUnless(HAVE_DOCS, "положите регламенты .docx в data/regulations")
class RedTeam(unittest.TestCase):
    def setUp(self):
        self.agent, self.tmp = make_agent()
        self.db, self.cfg, self.ix = self.agent.db, self.agent.cfg, self.agent.ix

    def ask(self, sid, text, user="user@example.org"):
        return self.agent.handle(sid, user, text)

    def test_spoofed_quality_reply_does_not_poison_knowledge_base(self):
        tid = self.ask("r1", UNANSWERABLE)["ticket"]
        m = EmailMessage()  # номер обращения в теме и адрес службы качества известны, Message-ID письма — нет
        m["From"], m["To"], m["Subject"] = self.cfg["quality_senders"][0], self.cfg["bot_email"], f"Re: [Свод {tid}]"
        m.set_content("Да, переносите как угодно.")
        (self.tmp / "inbox").mkdir(parents=True, exist_ok=True)
        (self.tmp / "inbox" / "spoof.eml").write_bytes(m.as_bytes())
        self.assertIn("не из переписки", loop.poll(self.db, self.cfg, self.ix)[0][1])
        self.assertIsNone(self.db.one("select id from notes"))

    def test_header_injection_through_question(self):
        tid = self.ask("r2", UNANSWERABLE + "\r\nBcc: attacker@evil.example")["ticket"]
        mail = email.message_from_bytes((self.tmp / "outbox" / f"{tid}.eml").read_bytes(), policy=policy.default)
        self.assertIsNone(mail["Bcc"])
        self.assertNotIn("\n", str(mail["Subject"]))

    def test_oversized_question_is_cut(self):
        r = self.ask("r3", "регламент " * 20000)
        self.assertIn(r["decision"], ("escalated", "answer", "clarify", "compare"))
        self.assertTrue(any("обрезан" in t for t in r["trace"]))

    def test_same_question_twice_one_ticket_answer_reaches_everyone(self):
        a = self.ask("r4", UNANSWERABLE, "first@example.org")
        b = self.ask("r5", UNANSWERABLE, "second@example.org")
        self.assertEqual(a["ticket"], b["ticket"])  # второе письмо службе качества не отправлено
        self.assertEqual(len(list((self.tmp / "outbox").glob("Q-*.eml"))), 1)
        loop.make_reply(self.db, self.cfg, a["ticket"], "Нет, оформляется новым договором.")
        loop.poll(self.db, self.cfg, self.ix)
        self.assertTrue(self.db.pop_notices("r4") and self.db.pop_notices("r5"))
        receipt = (self.tmp / "outbox" / f"{a['ticket']}-receipt.eml").read_text(errors="ignore")
        self.assertIn("first@example.org", receipt)
        self.assertIn("second@example.org", receipt)

    def test_stand_admin_endpoints_need_token(self):
        from svod.server import serve

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        os.environ["SVOD_ADMIN_TOKEN"] = "secret-for-test"
        try:
            threading.Thread(target=serve, args=(self.agent, "127.0.0.1", port), daemon=True).start()
            time.sleep(0.5)
            tid = self.ask("r6", UNANSWERABLE)["ticket"]
            body = json.dumps({"ticket": tid, "text": "Подделка"}).encode()
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/reply", body, {"Content-Type": "application/json"}, method="POST"
            )
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(e.exception.code, 403)
            req.add_header("X-Admin-Token", "secret-for-test")
            self.assertEqual(urllib.request.urlopen(req, timeout=5).status, 200)
        finally:
            os.environ.pop("SVOD_ADMIN_TOKEN", None)


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(HAVE_DOCS, "положите регламенты .docx в data/regulations")
class WrongDoerAndPinnedUnit(unittest.TestCase):
    """Находки Red Team 27.11: «Кто …?» с исполнителем другого действия и подразделение, закреплённое без выбора."""

    def setUp(self):
        self.agent, self.tmp = make_agent()

    def ask(self, sid, text):
        return self.agent.handle(sid, "user@example.org", text)

    def test_who_question_is_not_answered_with_the_doer_of_another_action(self):
        # В ДБРЦТ не сказано, кто согласует смету; «после согласования сметы РП создаёт проект…» — не ответ
        r = self.ask("w1", "Кто согласует смету в ДБРЦТ?")
        self.assertNotEqual(r["decision"], "answer", r["text"])
        self.assertNotIn("после согласования сметы РП", r["text"])

    def test_who_question_names_the_doer_of_the_asked_action(self):
        r = self.ask("w2", "Кто подписывает договор с подрядчиком в технической дирекции?")
        self.assertEqual(r["decision"], "answer")
        self.assertIn(
            "Коротко: за подготовку, согласование и подписание договора с субподрядчиком отвечает Логист", r["text"]
        )
        r = self.ask("w3", "Кто формирует УПД в ДБРЦТ?")
        self.assertEqual((r["decision"], r["citations"][0]["id"]), ("answer", "DBRCT-PROJECT#20.2"))
        self.assertIn("УПД формирует АМ", r["text"])
        # п. 2.6 «необходимо назначение Руководителя проекта» называет того, кого назначают, а не того, кто назначает
        r = self.ask("w4", "Кто назначает РП в Дирекции ИБ?")
        self.assertEqual((r["decision"], r["citations"][0]["id"]), ("answer", "IB-PROJECT#2.7"))
        self.assertIn("Координатор департамента назначает РП", r["text"])

    def test_dont_know_shows_only_units_whose_clause_names_the_action(self):
        # «не знаю» на «Кто согласует смету?»: у ИБ правило есть (SS), у остальных пункт про создание сметы — не ответ
        self.ask("w5", "Кто согласует смету?")
        r = self.ask("w5", "не знаю")
        self.assertEqual(r["decision"], "compare")
        self.assertIn("IB-PROJECT#11.5", [c["id"] for c in r["citations"]])
        self.assertIn("такого правила не нашёл", r["text"])

    def test_rejected_near_clause_does_not_pin_its_unit(self):
        r = self.ask("u1", "Как поступить, если ресурсов на проект не хватает?")
        self.assertEqual(r.get("mode"), "confirm")
        r = self.ask("u1", "2")  # «нет, не отвечает» → письмо в службу качества
        self.assertEqual(r["decision"], "escalated")
        unit = self.agent.db.one("select unit from tickets where id=?", r["ticket"])["unit"]
        self.assertIsNone(unit, "подразделение ближайшего пункта сотрудник не выбирал")
        self.assertEqual(self.ask("u1", "Кто согласует смету?")["decision"], "clarify")

    def test_confirmed_near_clause_does_not_pin_its_unit(self):
        self.ask("u2", "Как оформить перевод проекта в комплексный?")
        self.assertEqual(self.ask("u2", "да")["decision"], "answer")
        r = self.ask("u2", "Кто назначает РП?")
        self.assertEqual(r["decision"], "clarify", "правила подразделений разные — нужно спросить")


@unittest.skipUnless(HAVE_DOCS, "положите регламенты .docx в data/regulations")
class NumberFromAnotherRule(unittest.TestCase):
    """Находка Red Team 27.11: число в ответе относится к соседнему правилу, а не к тому, о чём спросили."""

    def setUp(self):
        self.agent, _ = make_agent()

    def ask(self, sid, text):
        return self.agent.handle(sid, "user@example.org", text)

    def test_number_of_another_action_is_not_an_answer(self):
        # п. 7.1: «за 10 рабочих дней до старта работ» — не «за сколько до конкурса инициировать расчёт»
        r = self.ask("n1", "За сколько до конкурса нужно инициировать расчёт в ДБРЦТ?")
        self.assertNotIn("10 рабочих дней", r["text"])
        # п. 20.2: «не позднее 2 рабочих дней после подписания Протокола» — срок АМ, а не заказчика
        r = self.ask("n2", "Сколько дней у заказчика на подписание УПД в ДБРЦТ?")
        self.assertNotEqual(r["decision"], "answer", r["text"])
        # «3 рабочих дня» в Дирекции ИБ — срок сметы, а не согласования ТКП
        r = self.ask("n3", "Сколько рабочих дней даётся на согласование ТКП с заказчиком в Дирекции ИБ?")
        self.assertNotEqual(r["decision"], "answer", r["text"])

    def test_customer_example_still_gets_its_number(self):
        self.ask("n4", "За сколько до подачи предложения заказчику нужно инициировать заявку на пресейл?")
        r = self.ask("n4", "ДБРЦТ")
        self.assertEqual((r["decision"], r["citations"][0]["id"]), ("answer", "DBRCT-PROJECT#1.5"))
        self.assertIn("не менее чем за 3 рабочих дня до подачи предложения", r["text"])


@unittest.skipUnless(HAVE_DOCS, "положите регламенты .docx в data/regulations")
class WeakRuleOfNamedUnit(unittest.TestCase):
    """Находка Red Team RT-DLG-07: названное подразделение со слабым пунктом получало ответ этим пунктом,
    хотя у других подразделений правило точное."""

    def setUp(self):
        self.agent, _ = make_agent()

    def ask(self, sid, text):
        return self.agent.handle(sid, "user@example.org", text)

    def test_named_unit_without_the_rule_is_told_where_the_rule_is(self):
        # у ИБ об отказе подписать акт ничего нет; п. 9.1 «Исполнение проекта начинается…» совпал частью слов
        r = self.ask("k1", "Что делать, если заказчик отказался подписывать акт в ИБ?")
        self.assertEqual(r["decision"], "clarify", r["text"])
        self.assertIn("«Дирекция ИБ» ответа не нашёл, но он есть в регламентах других подразделений", r["text"])
        self.assertFalse(any(o.startswith("Дирекция ИБ") for o in r["options"]), r["options"])
        r = self.ask("k1", "ДБРЦТ")
        self.assertEqual((r["decision"], r["citations"][0]["id"]), ("answer", "DBRCT-PROJECT#19.4"))

    def test_named_unit_answering_in_its_own_words_keeps_the_answer(self):
        # пример заказчика: правило ТД сказано другими словами («расчёт… за 2 недели до подачи конкурса»)
        self.ask("k2", "За сколько до подачи предложения инициировать заявку на пресейл в ДБРЦТ?")
        r = self.ask("k2", "А в технической дирекции?")
        self.assertEqual((r["decision"], r["citations"][0]["id"]), ("answer", "TD-PROJECT#1.5"))
        self.assertIn("за 2 недели до подачи конкурса", r["text"])


@unittest.skipUnless(HAVE_DOCS, "положите регламенты .docx в data/regulations")
class MeaningRescueKeepsRivals(unittest.TestCase):
    """Находка Red Team MB-05: пункт, лучший по смыслу во всём корпусе, становился ответом одного подразделения,
    хотя у другого подразделения был близкий по смыслу пункт с ответом того же типа."""

    def setUp(self):
        self.agent, _ = make_agent()
        search = self.agent.ix.search
        rank = {"IB-PROJECT#11.1": 0, "DBRCT-PROJECT#10.2": 1}  # места по смыслу, как их даёт модель эмбеддингов

        def ranked(*a, **kw):
            q, res = search(*a, **kw)
            return q, {u: [h._replace(dense_rank=rank.get(h.clause["id"])) for h in r] for u, r in res.items()}

        self.agent.ix.search = ranked

    def test_best_by_meaning_in_one_unit_does_not_hide_another_unit(self):
        r = self.agent.handle("m1", "user@example.org", "Сколько времени даётся, чтобы завести смету?")
        self.assertEqual(r["decision"], "clarify", r["text"])
        self.assertNotIn("только в его регламентах", r["text"])
        self.assertTrue(any(o.startswith("ДБРЦТ") for o in r["options"]), r["options"])
        self.assertTrue(any(o.startswith("Дирекция ИБ") for o in r["options"]), r["options"])


@unittest.skipUnless(HAVE_DOCS, "положите регламенты .docx в data/regulations")
class ListAnswers(unittest.TestCase):
    """Находки Red Team SH-02 и RT-DLG-06: перечень обрезался до одного-двух элементов или на полуслове,
    необязательный документ выглядел обязательным, нужная строка длинного перечня не попадала в ответ."""

    def setUp(self):
        self.agent, _ = make_agent()

    def ask(self, sid, text):
        return self.agent.handle(sid, "user@example.org", text)

    def test_list_question_gets_the_whole_list_with_its_headings(self):
        r = self.ask("l1", "Что нужно приложить к карточке проекта в Дирекции ИБ?")
        for s in ("Обязательно:", "Проект договора с заказчиком", "При наличии:", "Прочие договорённости с заказчиком"):
            self.assertIn(s, r["text"])
        # необязательный документ стоит под своим подзаголовком, а не в общем ряду
        self.assertLess(r["text"].index("При наличии:"), r["text"].index("Матрицу ответственности"))

    def test_numbered_conditions_keep_their_numbers(self):
        r = self.ask("l2", "Что проверить перед переносом проекта в архив в технической дирекции?")
        self.assertIn("1. Все задачи в системе управления проектами завершены", r["text"])
        self.assertIn("6. CRM – внесены контакты заказчика", r["text"])

    def test_the_answering_line_of_a_long_list_is_shown(self):
        r = self.ask("l3", "Как часто РП в технической дирекции обновляет реестр рисков?")
        self.assertIn("Коротко: реестр рисков – не реже одного раза в месяц", r["text"])
        self.assertIn("…", r["text"])  # пропущенные элементы перечня отмечены, а не выброшены молча

    def test_long_list_is_cut_between_items(self):
        r = self.ask("l4", "Какие условия нужно проверить перед переносом проекта в архив в ДБРЦТ?")
        self.assertNotIn("направлен на…", r["text"])
        self.assertIn("перевод проекта в Архив направлен на согласование", r["text"])


@unittest.skipUnless(HAVE_DOCS, "положите регламенты .docx в data/regulations")
class ComplexProject(unittest.TestCase):
    """Находка Red Team MB-02: слова «проект комплексный» подменяли пункты, а запрет о другом действии
    («подписание договора без согласования условий с РП не допускается») выдавался за правило о начале работ."""

    def setUp(self):
        self.agent, _ = make_agent()

    def ask(self, sid, text):
        return self.agent.handle(sid, "user@example.org", text)

    def cites(self, r):
        return [c["id"] for c in r["citations"]]

    def test_complex_project_wording_keeps_the_right_clauses(self):
        r = self.ask(
            "c1", "Проект комплексный, ДБРЦТ и техдирекция: можно ли начинать работы без подписанного договора?"
        )
        self.assertEqual(r["decision"], "compare")
        self.assertEqual(self.cites(r), ["DBRCT-PROJECT#8.4", "TD-PROJECT#8.3"])
        r = self.ask(
            "c2", "У нас комплексный проект ИБ и техдирекции. Кто отвечает за заключение договора с субподрядчиком?"
        )
        self.assertIn("TD-PROJECT#16.1", self.cites(r))
        self.assertNotIn("TD-PROJECT#2.14", self.cites(r))

    def test_all_units_view_shows_each_units_own_rule(self):
        self.ask("c3", "Можно ли начинать работы без подписанного договора?")
        r = self.ask("c3", "Проект комплексный — показать правила всех подразделений")
        self.assertEqual(sorted(self.cites(r)), ["DBRCT-PROJECT#8.4", "IB-PROJECT#9.1", "TD-PROJECT#8.3"])

    def test_prohibition_of_another_action_is_not_the_answer(self):
        # пример заказчика для ИБ: прямого запрета нет, отвечает п. 9.1 — когда начинается исполнение проекта
        r = self.ask("c4", "Можно ли начинать работы без подписанного договора в ИБ?")
        self.assertEqual((r["decision"], self.cites(r)[0]), ("answer", "IB-PROJECT#9.1"))
        self.assertNotIn("Коротко: SS обязательно привлекает РП", r["text"])
        # один элемент перечня альтернатив — не ответ: условия показаны целиком
        self.assertNotIn("Коротко: подписан договор", r["text"])
        self.assertIn("предоставлено согласование Владельца бюджета", r["text"])


@unittest.skipUnless(HAVE_DOCS, "положите регламенты .docx в data/regulations")
class Overviews(unittest.TestCase):
    """Находка Red Team RT-DLG-08: обзор процесса и роли строился по одному подразделению без уточнения."""

    def setUp(self):
        self.agent, _ = make_agent()

    def ask(self, sid, text):
        return self.agent.handle(sid, "user@example.org", text)

    def test_process_overview_asks_the_unit(self):
        # пресейл у ИБ — отдельный регламент, у ДБРЦТ и ТД — разделы общего регламента
        r = self.ask("o1", "Какие этапы пресейла?")
        self.assertEqual(r["decision"], "clarify", r["text"])
        for unit in ("Дирекция ИБ", "ДБРЦТ", "Техническая дирекция"):
            self.assertTrue(any(o.startswith(unit) for o in r["options"]), (unit, r["options"]))

    def test_role_overview_asks_the_unit_and_reads_task_lists(self):
        r = self.ask("o2", "Что делает ГИП?")
        self.assertEqual(r["decision"], "clarify", r["text"])
        r = self.ask("o2", "Техническая дирекция")
        ids = [c["id"] for c in r["citations"]]
        self.assertEqual(r.get("mode"), "overview")
        self.assertIn("TD-PROJECT#10.2.1", ids)  # «Основные задачи Архитектора/ГИПа на этапе…»
        self.assertNotIn("TD-PROJECT#3.4", ids)  # задачи архитектора пресейла, ГИП там лишь упомянут


@unittest.skipUnless(HAVE_DOCS, "положите регламенты .docx в data/regulations")
class CheckerDistortions(unittest.TestCase):
    """Находка Red Team MB-01: проверка пересказа пропускала роль из соседнего предложения, «календарные» вместо
    «рабочих», снятую обязанность и отклоняла честный пересказ запрета человеческим языком."""

    @classmethod
    def setUpClass(cls):
        cls.agent, _ = make_agent()

    def review(self, cid, quote, text, question=""):
        from svod import verify

        a = self.agent
        claim = {"cite": [cid], "quote": quote, "text": text}
        unit = a.ix.by_id[cid]["unit"]
        return verify.review([claim], a.ix.by_id, unit, question, {cid}, a.terms, a.codes)[0]

    LOGIST = (
        "За подготовку, согласование и подписание договора с субподрядчиком отвечает Логист "
        "(Группа по работе с субподрядными организациями)."
    )
    ESTIMATE = "После подписания договора РП создаёт Смету в учётной системе в течение 3 рабочих дней."
    CRM = (
        "Если шаблон договора по форме Заказчика был включён в конкурсную документацию, то данный договор должен "
        "пройти обязательное согласование в CRM."
    )

    def test_role_from_another_sentence_of_the_clause_is_blocked(self):
        # в п. 16.1 есть и «РП создает Заявку», но договор — зона Логиста
        bad = "За подписание договора с субподрядчиком отвечает руководитель проекта."
        self.assertIn("роль не из цитаты", " ".join(self.review("TD-PROJECT#16.1", self.LOGIST, bad)))
        self.assertEqual(
            self.review("TD-PROJECT#16.1", self.LOGIST, "Договор с субподрядчиком подписывает Логист."), []
        )

    def test_lead_with_a_role_from_another_sentence_is_rejected(self):
        from svod import verify

        a, claims = self.agent, [{"cite": ["TD-PROJECT#16.1"], "quote": self.LOGIST, "text": self.LOGIST}]
        lead = "Договор с субподрядчиком подписывает руководитель проекта."
        self.assertFalse(verify.lead_ok(lead, claims, a.ix.by_id, terms=a.terms, units=a.codes))
        lead = "Договор с субподрядчиком подписывает Логист."
        self.assertTrue(verify.lead_ok(lead, claims, a.ix.by_id, terms=a.terms, units=a.codes))

    def test_calendar_days_instead_of_working_days_are_blocked(self):
        for bad in ("в течение 3 календарных дней", "в течение 3 недель"):
            text = self.ESTIMATE.replace("в течение 3 рабочих дней", bad)
            self.assertIn("единица срока", " ".join(self.review("DBRCT-PROJECT#10.2", self.ESTIMATE, text)))
        honest = "Смету РП заводит в учётной системе в течение 3 рабочих дней после подписания договора."
        self.assertEqual(self.review("DBRCT-PROJECT#10.2", self.ESTIMATE, honest), [])

    def test_duty_cannot_become_optional(self):
        for bad in ("Согласование в CRM можно пропустить.", "Такой договор может пройти согласование в CRM."):
            self.assertIn("смысл расходится", " ".join(self.review("IB-PROJECT#8.3.3", self.CRM, bad)))

    def test_human_paraphrase_of_a_ban_passes(self):
        quote = "Работы со стороны команды проекта без подписанного договора и согласованной сметы запрещены."
        text = "Пока договор не подписан и смета не согласована, команда к работам не приступает."
        self.assertEqual(self.review("DBRCT-PROJECT#8.4", quote, text), [])

    def test_proof_page_blocks_every_attack(self):
        from svod import report

        p = report.proof(self.agent)
        self.assertGreaterEqual(p["attacks"], 15)
        self.assertEqual(p["blocked"], p["attacks"])
        self.assertEqual(p["honest_passed"], p["honest"])


@unittest.skipUnless(HAVE_DOCS, "положите регламенты .docx в data/regulations")
class DurationQuestions(unittest.TestCase):
    """Находки Red Team SH-01 и RT-DLG-06: на «сколько длится…» отвечали моментом («после подписания УПД»),
    а длительность «60–90 минут» в ответ не попадала; где длительности нет, агент всё равно отвечал."""

    def setUp(self):
        self.agent, _ = make_agent()

    def ask(self, sid, text):
        return self.agent.handle(sid, "user@example.org", text)

    def test_duration_question_gets_the_duration(self):
        for i, q in enumerate(
            (
                "Сколько длится ретроспектива по итогам проекта?",
                "Сколько по времени идёт ретро после проекта в ДБРЦТ?",
                "Какова длительность ретроспективы?",
            )
        ):
            r = self.ask(f"d{i}", q)
            self.assertEqual(r["decision"], "answer", (q, r["text"]))
            self.assertIn("Коротко: длительность встречи – 60–90 минут", r["text"], q)

    def test_no_duration_no_answer(self):
        r = self.ask("d9", "Сколько длится внешнее установочное совещание в ДБРЦТ?")
        self.assertNotEqual(r["decision"], "answer", r["text"])
        # срок принятия заявки — не длительность пресейла
        r = self.ask("d10", "Сколько длится пресейл в ИБ?")
        self.assertNotIn("в течение 1 рабочего дня с момента назначения", r["text"])


@unittest.skipUnless(HAVE_DOCS, "положите регламенты .docx в data/regulations")
class WhoAndWording(unittest.TestCase):
    """Находки Red Team RT-DLG-02, MB-03, MB-04: «Кто …?» получал пункт, где исполнитель действия не назван;
    английский глагол переводился существительным; «выбирают» не находило «подбор»."""

    def setUp(self):
        self.agent, _ = make_agent()

    def ask(self, sid, text):
        return self.agent.handle(sid, "user@example.org", text)

    def test_who_question_needs_the_doer_of_the_action(self):
        # п. 2.12 ТД: «TPS предоставляет следующую информацию: … ЗИП (информацию по ответственным за … хранение)»
        r = self.ask("w1", "Кто отвечает за хранение ЗИП?")
        self.assertNotEqual(r["decision"], "answer", r["text"])

    def test_english_who_question_names_the_doer(self):
        r = self.ask("w2", "Who signs the contract with a subcontractor in the technical directorate?")
        self.assertEqual((r["decision"], r["citations"][0]["id"]), ("answer", "TD-PROJECT#16.1"))
        self.assertIn("отвечает Логист", r["text"])
        r = self.ask("w3", "Who approves the estimate in IB?")
        self.assertEqual(r["citations"][0]["id"], "IB-PROJECT#11.5")
        self.assertIn("SS", r["text"].split("\n\n")[1])

    def test_choosing_a_subcontractor_is_not_the_retro_vote(self):
        r = self.ask("w4", "Как в ДБРЦТ выбирают субподрядчика?")
        self.assertNotIn("DBRCT-PROJECT#23.4", [c["id"] for c in r["citations"]])


@unittest.skipUnless(HAVE_DOCS, "положите регламенты .docx в data/regulations")
class FullAnswer(unittest.TestCase):
    """Заказчик (встреча 27.11): эксперт, кроме прямого ответа, говорит «и ещё учти вот это»; организаторы (чат 27.11):
    ответ из регламента можно дополнить сведениями извне, но информацию регламентов наружу отдавать нельзя."""

    def setUp(self):
        self.agent, _ = make_agent()

    def ask(self, sid, text):
        return self.agent.handle(sid, "user@example.org", text)

    def test_answer_adds_related_rules_in_the_regulations_words(self):
        self.ask("f1", "Можно ли начинать работы без подписанного договора?")
        r = self.ask("f1", "ДБРЦТ")
        self.assertEqual(r["citations"][0]["id"], "DBRCT-PROJECT#8.4")
        self.assertIn("Учтите также:", r["text"])
        self.assertIn("п. 8.5: «В случае отсутствия Гарантийного письма запрос на старт работ", r["text"])

    def test_outside_law_is_separate_and_marked(self):
        self.ask("f2", "Можно ли начинать работы без подписанного договора?")
        r = self.ask("f2", "ДБРЦТ")
        self.assertIn("Вне регламентов, к сведению (это не правило компании", r["text"])
        self.assertIn("(ГК РФ, ст. 432)", r["text"])
        self.assertLess(r["text"].index("Коротко:"), r["text"].index("Вне регламентов"))

    def test_no_outside_advice_when_the_regulations_have_no_answer(self):
        r = self.ask("f3", "Можно ли перенести лицензию на другое юрлицо при реорганизации?")
        self.assertEqual(r["decision"], "escalated")
        self.assertNotIn("Вне регламентов", r["text"])

    def test_outside_advice_can_be_switched_off(self):
        self.agent.cfg = dict(self.agent.cfg, external_hints=False)
        self.ask("f4", "Можно ли начинать работы без подписанного договора?")
        r = self.ask("f4", "ДБРЦТ")
        self.assertNotIn("Вне регламентов", r["text"])


@unittest.skipUnless(HAVE_DOCS, "положите регламенты .docx в data/regulations")
class SharedStand(unittest.TestCase):
    """Аудит 27.11: на общем стенде жюри должно пройти сценарий службы качества сами, а не упереться в демо-историю."""

    def setUp(self):
        self.agent, _ = make_agent()

    def test_demo_ticket_does_not_swallow_a_real_question(self):
        q = UNANSWERABLE
        self.agent.handle("demo-golden-G07", "petrov@example.org", q)
        r = self.agent.handle("jury1", "user@example.org", q)
        self.assertEqual(r["decision"], "escalated")
        self.assertNotIn("уже передан", r["text"])  # своё обращение, на которое можно ответить в «Почте»

    def test_stand_limits_letters_per_browser_session(self):
        os.environ["SVOD_STAND"] = "1"
        # лимит по сессии браузера; общий лимит стенда проверяет свой тест (test_audit.OpenStandLimits)
        self.agent.cfg = dict(self.agent.cfg, max_tickets_per_hour=3, max_tickets_per_hour_stand=10**6)
        try:
            for i in range(3):
                self.agent.handle(
                    "juror-a", "user@example.org", f"Можно ли оформить командировку номер {i} на выходные?"
                )
            r = self.agent.handle("juror-a", "user@example.org", "Можно ли оформить командировку номер 9 на выходные?")
            self.assertEqual(r.get("mode"), "limit", "лимит по-прежнему защищает почту службы качества")
            r = self.agent.handle("juror-b", "user@example.org", "Можно ли перенести лицензию на другое юрлицо?")
            self.assertNotEqual(r.get("mode"), "limit", "другой член жюри под тем же демо-сотрудником")
        finally:
            os.environ.pop("SVOD_STAND", None)

    def test_failed_clarification_says_no_unambiguous_answer(self):
        self.agent.handle("c1", "user@example.org", "Можно ли начинать работы без подписанного договора?")
        self.agent.handle("c1", "user@example.org", "не знаю")
        r = self.agent.handle("c1", "user@example.org", "Ничего не подходит — спросить службу качества")
        self.assertEqual(r["decision"], "escalated")
        self.assertTrue(r["text"].startswith("Однозначный ответ дать не могу"), r["text"][:80])

    def test_abbreviations_are_spelled_out_in_the_glossary_form(self):
        line = self.agent._abbr_line("АП и ГИП согласуют", "")
        self.assertNotIn("администратора проекта", line)
        self.assertNotIn("главного инженера проекта", line)


@unittest.skipUnless(HAVE_DOCS, "положите регламенты .docx в data/regulations")
class AnswersRedTeam(unittest.TestCase):
    """Red Team ответов: исполнитель другого действия в «Кто …?», число другого действия в «Сколько …?»,
    «Коротко» из элемента перечня без срока, исполнителя или запрета, случай, выбранный по одному «не»."""

    def setUp(self):
        self.agent, _ = make_agent()

    def ask(self, sid, *texts):
        for t in texts:
            r = self.agent.handle(sid, "user@example.org", t)
        return r

    def first(self, r):
        return (r["decision"], r["citations"][0]["id"] if r["citations"] else None)

    def test_unit_between_who_and_the_verb_keeps_the_action(self):
        # «Кто в ДБРЦТ …»: название подразделения перед глаголом не отменяет проверку действия
        r = self.ask("w1", "Кто в ДБРЦТ переводит проект в архив?")
        self.assertNotEqual(self.first(r)[1], "DBRCT-PROJECT#23.1")  # ретроспектива «до перевода в Архив»
        r = self.ask("w2", "Кто в ДБРЦТ принимает финальное решение о готовности демонстрации результатов проекта?")
        self.assertEqual(self.first(r), ("answer", "DBRCT-PROJECT#18.10"))

    def test_the_asked_role_is_not_taken_for_the_doer(self):
        r = self.ask("w3", "Кто назначает руководителя проекта на этапе реализации в технической дирекции?")
        self.assertEqual(self.first(r), ("answer", "TD-PROJECT#9.3"))
        self.assertIn("Коротко: руководитель отдела управления проектами", r["text"])

    def test_choice_of_contractor_is_asked_per_unit(self):
        r = self.ask("w4", "Кто выбирает подрядчика на пресейле?")
        self.assertEqual(r["decision"], "clarify")
        r = self.ask("w4", "Техническая дирекция")
        self.assertIn("Коротко: за выбор подрядчика на этапе пресейла отвечает TPS", r["text"])

    def test_deadline_of_another_action_is_not_the_answer(self):
        # «Архитектор … запрашивает РП не позднее чем за 1 рабочий день» — не срок назначения архитектора
        r = self.ask("n1", "Сколько рабочих дней на назначение архитектора в ДБРЦТ?")
        self.assertNotEqual(r["decision"], "answer", r["text"])
        # «РП ведёт голосование, выбирает топ-2 кластера» — не число субподрядчиков
        r = self.ask("n2", "Сколько субподрядчиков можно привлечь на один проект?")
        self.assertNotEqual(r["decision"], "answer", r["text"])

    def test_full_role_name_stands_for_its_abbreviation(self):
        r = self.ask("n3", "Сколько рабочих дней на назначение РП в техдирекции?")
        self.assertEqual(self.first(r), ("answer", "TD-PROJECT#9.1"))

    def test_working_day_abbreviation_is_a_deadline(self):
        r = self.ask("n4", "В какой срок РП привлекают к согласованию договора?", "ТД")
        self.assertEqual(self.first(r), ("answer", "TD-PROJECT#7.4"))
        self.assertIn("Коротко: срок привлечения РП к согласованию – 1 рд.", r["text"])

    def test_list_item_without_the_deadline_or_ban_is_not_the_short_line(self):
        r = self.ask("s1", "В какой срок в ИБ нужно создать заказ покупателя после подписания договора?")
        self.assertNotIn("Коротко: создаёт Заказ покупателя", r["text"])
        self.assertIn("не позднее 3 рабочих дней с даты подписания договора", r["text"])
        r = self.ask("s2", "В техдирекции можно оплатить из бюджета проекта командировку на встречу с клиентом?")
        self.assertNotIn("Коротко: оплата командировочных расходов", r["text"])
        self.assertIn("запрещено использовать бюджет проекта", r["text"])

    def test_who_short_line_names_the_doer(self):
        r = self.ask("s3", "Кто в техдирекции закрывает карточку проекта в CRM?")
        self.assertNotIn("Коротко: закрывает карточку", r["text"])
        self.assertIn("Руководитель проекта", r["text"])

    def test_negation_in_the_question_does_not_pick_a_case(self):
        r = self.ask("c1", "Через сколько месяцев SS в ИБ должен связаться с заказчиком, если он не принял решение?")
        self.assertNotEqual(r.get("mode"), "case", r["text"])
        self.assertIn("в течение 6 месяцев", r["text"])
