"""Проверка пересказа: срок с тем же числом, но другим направлением или событием, размытый срок, выпавшая часть
составного условия. Чистые строки, регламенты не нужны: тест идёт и в CI."""

import unittest

from svod import verify

CLAUSE = {
    "X#1": {
        "text": "Заявка должна быть инициирована не менее чем за 3 рабочих дня до подачи предложения Заказчику. "
        "Начало работ без подписанного договора и согласованной сметы запрещено.",
        "crumb": "",
        "ref": "п. 1",
        "unit": "U",
    },
    "X#2": {
        "text": "РП должен согласовать смету с SS. Смета создаётся в течение 3 рабочих дней, если иное не согласовано "
        "с Директором направления. Согласование сметы обязательно.",
        "crumb": "",
        "ref": "п. 2",
        "unit": "U",
    },
}
TERM = "Заявка должна быть инициирована не менее чем за 3 рабочих дня до подачи предложения Заказчику."
BAN = "Начало работ без подписанного договора и согласованной сметы запрещено."


def problems(text, quote, cid="X#1"):
    return verify.review([{"text": text, "quote": quote, "cite": [cid]}], CLAUSE, "U", "", {"X#1", "X#2"})[0]


class DeadlineAndConditionChecks(unittest.TestCase):
    def test_flipped_deadline_direction_is_blocked(self):
        got = problems(TERM.replace("до подачи", "после подачи"), TERM)
        self.assertIn("направление срока перевёрнуто: «до» и «после»", got)

    def test_deadline_tied_to_another_event_is_blocked(self):
        got = problems(TERM.replace("подачи предложения Заказчику", "старта работ"), TERM)
        self.assertIn("срок привязан к событию не из цитаты", got)

    def test_hedge_on_exact_deadline_is_blocked(self):
        got = problems(TERM.replace("за 3", "примерно за 3"), TERM)
        self.assertIn("оговорка «примерно», которой нет в пункте", got)

    def test_dropped_part_of_compound_condition_is_blocked(self):
        got = problems("Начало работ без договора запрещено.", BAN)
        self.assertTrue(any(p.startswith("выпала часть составного условия") for p in got), got)

    def test_duty_turned_into_advice_or_waived_is_blocked(self):
        q = "РП должен согласовать смету с SS."
        self.assertTrue(problems("РП рекомендуется согласовать смету с SS.", q, "X#2"))
        q2 = "Согласование сметы обязательно."
        self.assertTrue(problems("Согласовывать смету не надо.", q2, "X#2"))

    def test_weakened_condition_or_other_party_is_blocked(self):
        got = problems("Начало работ без подписанного договора или согласованной сметы запрещено.", BAN)
        self.assertIn("«или» там, где в пункте его нет: условие ослаблено", got)
        # обязанность размыта оговоркой, даже если «должен» осталось
        q = "РП должен согласовать смету с SS."
        for t in (
            "Как правило, РП должен согласовать смету с SS.",
            "По возможности РП согласует смету с SS.",
            "Это рекомендация, а не требование: РП согласует смету с SS.",
        ):
            self.assertTrue(problems(t, q, "X#2"), t)
        self.assertEqual(problems(q, q, "X#2"), [])
        # другая сторона договора
        got = problems(TERM.replace("Заказчику", "Подрядчику"), TERM)
        self.assertTrue(any("роль" in p for p in got), got)

    def test_dropped_caveat_is_blocked(self):
        q = "Смета создаётся в течение 3 рабочих дней, если иное не согласовано с Директором направления."
        got = problems("Смета создаётся в течение 3 рабочих дней.", q, "X#2")
        self.assertTrue(any(p.startswith("из пересказа выпала оговорка") for p in got), got)
        self.assertEqual(problems(q, q, "X#2"), [])

    def test_faithful_retelling_passes(self):
        self.assertEqual(problems("По регламенту " + TERM[0].lower() + TERM[1:], TERM), [])
        self.assertEqual(
            problems("Начинать работы без подписанного договора и согласованной сметы запрещено.", BAN), []
        )
        self.assertEqual(problems(TERM, TERM), [])


if __name__ == "__main__":
    unittest.main()
