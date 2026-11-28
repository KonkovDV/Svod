"""Расчёт стоимости «Свода» по шаблону организаторов «ИИкузница 2026 — калькулятор экономики решения».

Лист «Расчёт» повторяет образец (A1:I19): жёлтое заполняется, серая строка — пример, остальное считается формулами.
Лист «Из чего складывается» — полная структура стоимости: заказчик оценивает логику расчёта, а не саму цифру.
Лист «Бизнес-эффект» — три сценария на цифрах заказчика (те же формулы, что в docs/COST.md).
Лист «Источники» — откуда взято каждое число.

Допущения — config/economics.json, замеры — docs/evidence.json. Запуск из корня (нужен openpyxl):
  python scripts/build_cost.py [docs/cost/svod-cost.xlsx]
Формулы пересчитывает Excel или LibreOffice при открытии файла.
"""

import json
import sys
from pathlib import Path

from openpyxl import Workbook
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.worksheet.datavalidation import DataValidation

ROOT = Path(__file__).resolve().parent.parent
ECO = json.loads((ROOT / "config" / "economics.json").read_text("utf-8"))
EV = {k: v["v"] for k, v in json.loads((ROOT / "docs" / "evidence.json").read_text("utf-8")).items()}
C = ECO["общее"]
OUT = sys.argv[1] if len(sys.argv) > 1 else str(ROOT / "docs" / "cost" / "svod-cost.xlsx")

RED = "C8102E"
YELLOW = PatternFill("solid", fgColor="FFF2CC")
GREY = PatternFill("solid", fgColor="EDEDED")
REDFILL = PatternFill("solid", fgColor=RED)
TOTAL = PatternFill("solid", fgColor="E7E6E6")
F = "Arial"
thin = Side(style="thin", color="BFBFBF")
BOX = Border(left=thin, right=thin, top=thin, bottom=thin)


def font(**kw):
    return Font(name=F, **kw)


def head(ws, row, cols):
    for col, text in cols:
        c = ws[f"{col}{row}"]
        c.value = text
        c.font = font(bold=True, color="FFFFFF", size=10)
        c.fill = REDFILL
        c.alignment = Alignment(wrap_text=True, vertical="center")
        c.border = BOX


def inp(c, value, fmt=None, note=None):
    c.value = value
    c.fill = YELLOW
    c.font = font(color="0000FF", size=10)
    c.border = BOX
    if fmt:
        c.number_format = fmt
    if note:
        c.comment = Comment(note, "Свод")


def calc(c, formula, fmt=None, bold=False):
    c.value = formula
    c.font = font(size=10, bold=bold)
    c.border = BOX
    if fmt:
        c.number_format = fmt


wb = Workbook()

# ---------------------------------------------------------------- Лист 1: точно по образцу организаторов
ws = wb.active
ws.title = "Расчёт"
widths = {"A": 46, "B": 34, "C": 11, "D": 11, "E": 11, "F": 12, "G": 12, "H": 9, "I": 16}
for k, v in widths.items():
    ws.column_dimensions[k].width = v

ws["A1"] = "ИИкузница 2026 — калькулятор экономики решения"
ws["A1"].font = font(bold=True, size=14)
ws["A2"] = (
    "Жёлтое заполняете вы, серая строка — пример (в расчёт не входит), остальное считается само. "
    "Все суммы в рублях без НДС. ~10 минут."
)
ws["A2"].font = font(italic=True, size=9, color="595959")
ws["A3"] = "Курс доллара — курс ЦБ РФ на 26.11.2026, ₽ за 1 $ (нужен, если цена модели в $) →"
ws["A3"].font = font(italic=True, size=9, color="595959")
inp(
    ws["I3"],
    82.3130,
    "0.0000",
    "Официальный курс ЦБ РФ на 26.11.2026: https://www.cbr.ru/scripts/XML_daily.asp?date_req=26/11/2026",
)

ws["A5"] = "Модели на один запрос"
ws["A5"].font = font(bold=True, size=11, color=RED)
ws["A6"] = (
    "Строка на каждый шаг агента, который вызывает модель. Токены — по замеру на вашем демо. Цена — за 1 млн токенов "
    "(если в прайсе за 1000 — умножьте на 1000). Своя модель на своих серверах: цена 0, затраты на серверы — в комментарии."
)
ws["A6"].font = font(italic=True, size=9, color="595959")

head(
    ws,
    7,
    [
        ("A", "Шаг агента"),
        ("B", "Модель"),
        ("C", "Вызовов на запрос"),
        ("D", "Токенов на входе"),
        ("E", "Токенов на выходе"),
        ("F", "Цена входа за 1 млн"),
        ("G", "Цена выхода за 1 млн"),
        ("H", "Валюта"),
        ("I", "₽ на 1 запрос"),
    ],
)
ws.row_dimensions[7].height = 30

# серая строка-пример, как в образце
for col, v in zip("ABCDEFGH", ["Пример: ответ на вопрос", "[модель]", 1, 1200, 300, 0.15, 0.60, "$"], strict=True):
    c = ws[f"{col}8"]
    c.value = v
    c.fill = GREY
    c.font = font(italic=True, size=10, color="7F7F7F")
    c.border = BOX
ws["I8"] = '=IF($I$3="","впишите курс $",C8*(D8*F8+E8*G8)/1000000*IF(H8="$",$I$3,1))'
ws["I8"].fill, ws["I8"].font, ws["I8"].border = GREY, font(italic=True, size=10, color="7F7F7F"), BOX
ws["I8"].number_format = "0.0000"

# Замер: 115 контрольных вопросов, Mistral Small 3.2 через OpenRouter, все шаги агента (docs/eval/llm_openrouter_mistral32.json)
MISTRAL = "Mistral Small 3.2 24B Instruct 2506 (Mistral AI)"
RUN = (
    "Замер: "
    "115 контрольных вопросов, все шаги агента (docs/eval/llm_openrouter_mistral32.json): 79 вызовов, 59 676 токенов на входе и 13 549 на выходе."
)
steps = [
    (
        "Пересказ найденного пункта простым языком; каждое утверждение затем проверяет код",
        MISTRAL,
        "=64/115",
        "=59676/79",
        "=13549/79",
        0.10,
        0.30,
        "$",
        "Модель вызвана в 64 вопросах из 115: остальные агент закрыл без неё (уточнение, письмо в службу качества, готовое разъяснение). "
        + RUN,
    ),
    (
        "Повторный пересказ после замечаний проверки",
        MISTRAL,
        "=7/115",
        "=59676/79",
        "=13549/79",
        0.10,
        0.30,
        "$",
        "7 повторов на 115 вопросов. Токены на вызов — среднее по всем вызовам: отдельно по шагам токены не замерялись, сумма строк равна замеру.",
    ),
    (
        "Переформулировка вопроса в серой зоне (сотрудник подтверждает её)",
        MISTRAL,
        "=8/115",
        "=59676/79",
        "=13549/79",
        0.10,
        0.30,
        "$",
        "8 переформулировок на 115 вопросов. Токены на вызов — среднее по всем вызовам.",
    ),
    (
        "Смысловой поиск: эмбеддинг вопроса на процессоре своего сервера",
        "intfloat/multilingual-e5-small (MIT), свой сервер",
        1,
        0,
        0,
        0,
        0,
        "₽",
        "Своя модель на своём сервере: цена 0, сервер учтён в листе «Из чего складывается». Поиск, уточнение, решение об ответе, проверка пересказа и почта модель не вызывают.",
    ),
]
for i, (a, b, cc, d, e, f, g, h, note) in enumerate(steps, 9):
    inp(ws[f"A{i}"], a)
    ws[f"A{i}"].alignment = Alignment(wrap_text=True, vertical="top")
    inp(ws[f"B{i}"], b)
    ws[f"B{i}"].alignment = Alignment(wrap_text=True, vertical="top")
    inp(ws[f"C{i}"], cc, "0.000", note)
    inp(ws[f"D{i}"], d, "#,##0")
    inp(ws[f"E{i}"], e, "#,##0")
    inp(ws[f"F{i}"], f, "0.00")
    inp(ws[f"G{i}"], g, "0.00")
    inp(ws[f"H{i}"], h)
    calc(
        ws[f"I{i}"],
        f'=IF(AND(H{i}="$",$I$3=""),"впишите курс $",C{i}*(D{i}*F{i}+E{i}*G{i})/1000000*IF(H{i}="$",$I$3,1))',
        "0.0000",
    )
    ws.row_dimensions[i].height = 42
dv = DataValidation(type="list", formula1='"$,₽"', allow_blank=True)
ws.add_data_validation(dv)
dv.add("H9:H12")

ws["A13"] = "Итого модели на 1 запрос"
ws["A13"].font = font(bold=True, size=10)
for col in "ABCDEFGH":
    ws[f"{col}13"].fill = TOTAL
    ws[f"{col}13"].border = BOX
calc(ws["I13"], "=SUM(I9:I12)", "0.0000", bold=True)
ws["I13"].fill = TOTAL

ws["A16"] = "Комментарий: допущения, ссылки на прайсы, затраты на свои серверы, что может изменить цифры (до 3 строк)"
ws["A16"].font = font(bold=True, size=10, color=RED)
comments = [
    "1) Токены — замер на 115 контрольных вопросах, все шаги агента; модель нужна в 56 % вопросов, остальное решает код за миллисекунды. "
    "Цены — официальный провайдер Mistral AI: $0,10 / $0,30 за 1 млн токенов (mistral.ai/pricing); курс ЦБ на 26.11.2026.",
    "2) Свои серверы: агент и поиск — процессор, 2 ядра и 4 ГБ памяти; в контуре заказчика модель T-lite-it-2.1 (Apache-2.0) на доле общей видеокарты: "
    "5,9 с T4 на вопрос. Полный расчёт с инфраструктурой, нагрузкой и временем службы качества — лист «Из чего складывается».",
    "3) Цифры меняют: доля вопросов, где нужна модель (сейчас 56 %), длина пунктов регламентов, выбор модели (Qwen3-Next 80B дороже в 7,9 раза), "
    "цена видеокарты в контуре и загрузка общей видеокарты другими задачами.",
]
for k, t in enumerate(comments, 17):
    ws.merge_cells(f"A{k}:I{k}")
    ws[f"A{k}"] = t
    ws[f"A{k}"].font = font(size=9)
    ws[f"A{k}"].alignment = Alignment(wrap_text=True, vertical="top")
    ws.row_dimensions[k].height = 40
ws.freeze_panes = "A8"

# ---------------------------------------------------------------- Лист 2: из чего складывается стоимость
w2 = wb.create_sheet("Из чего складывается")
for k, v in {"A": 52, "B": 16, "C": 14, "D": 62}.items():
    w2.column_dimensions[k].width = v
w2["A1"] = "Из чего складывается стоимость «Свода» — логика расчёта"
w2["A1"].font = font(bold=True, size=14)
w2["A2"] = (
    "Жёлтое — допущения, их можно менять; остальное считается. Суммы в рублях без НДС. Заказчик на встрече 27.11: "
    "оценивается не сама цифра, а то, насколько полно понятно, из чего она складывается."
)
w2["A2"].font = font(italic=True, size=9, color="595959")
w2.merge_cells("A2:D2")
w2["A2"].alignment = Alignment(wrap_text=True)
w2.row_dimensions[2].height = 30

r = 4


def section(title):
    global r
    head(w2, r, [("A", title), ("B", "Значение"), ("C", "Единица"), ("D", "Откуда и как считается")])
    r += 1


def line(label, value, unit, how, kind="calc", fmt="#,##0.00"):
    """kind: in — допущение (жёлтое), calc — формула. Возвращает адрес значения."""
    global r
    w2[f"A{r}"] = label
    w2[f"A{r}"].font = font(size=10)
    w2[f"A{r}"].alignment = Alignment(wrap_text=True, vertical="top")
    w2[f"A{r}"].border = BOX
    (inp if kind == "in" else calc)(w2[f"B{r}"], value, fmt)
    w2[f"C{r}"] = unit
    w2[f"C{r}"].font = font(size=10)
    w2[f"C{r}"].border = BOX
    w2[f"D{r}"] = ("Расчёт: " + how[1:].strip()) if how.startswith("=") else how  # не формула, а пояснение
    w2[f"D{r}"].font = font(size=9, color="404040")
    w2[f"D{r}"].alignment = Alignment(wrap_text=True, vertical="top")
    w2[f"D{r}"].border = BOX
    w2.row_dimensions[r].height = 30
    addr = f"B{r}"
    r += 1
    return addr


section("1. Нагрузка")
per_day = line(
    "Вопросов к агенту в день",
    C["вопросов_к_агенту_в_день"],
    "вопросов",
    "Q&A 27.11: 100–120 вопросов в день к нынешнему боту на реальной базе (карточка — до 200). Подставьте свою нагрузку.",
    "in",
    "#,##0",
)
days = line(
    "Рабочих дней в месяц",
    C["рабочих_дней_в_месяце"],
    "дней",
    "Допущение: вопросы задают в рабочие дни.",
    "in",
    "#,##0",
)
per_month = line("Вопросов в месяц", f"={per_day}*{days}", "вопросов", "= вопросов в день × рабочих дней", fmt="#,##0")
share = line(
    "Доля вопросов, где нужна модель",
    "=64/115",
    "доля",
    "Замер: модель вызвана в 64 вопросах из 115; остальные агент закрывает кодом (уточнение, письмо, готовое разъяснение).",
    fmt="0%",
)
r += 1

section("2. Модель через API (стенд жюри)")
api_req = line(
    "Модель на 1 запрос",
    "='Расчёт'!I13",
    "₽",
    "Лист «Расчёт»: все шаги агента, цены Mistral AI, курс ЦБ.",
    fmt="0.0000",
)
api_month = line("Модель в месяц", f"={api_req}*{per_month}", "₽/мес", "= ₽ на запрос × вопросов в месяц")
cpu_srv = line(
    "Сервер агента: 2 ядра, 4 ГБ памяти, 40 ГБ диска",
    C["сервер_агента_рублей_в_месяц"],
    "₽/мес",
    "Допущение: облачный сервер на процессоре в российском дата-центре; сверить с прайсом провайдера. Поиск, проверка и почта работают на нём, видеокарта не нужна.",
    "in",
    "#,##0",
)
api_total = line(
    "Итого вариант API в месяц", f"={api_month}+{cpu_srv}", "₽/мес", "= модель + сервер агента", fmt="#,##0"
)
api_one = line(
    "Итого вариант API на 1 запрос",
    f"=IF({per_month}=0,0,{api_total}/{per_month})",
    "₽",
    "= итого в месяц / вопросов в месяц",
    fmt="0.00",
)
r += 1

section("3. Своя модель в контуре заказчика (T-lite-it-2.1, без внешних API)")
gpu_s = line(
    "Работа видеокарты T4 в среднем на вопрос",
    5.9,
    "с",
    "Замер на Kaggle, прогон 11: 677 с работы Tesla T4 на 115 вопросов, T-lite-it-2.1 Q4_K_M, все шаги агента (docs/eval/kaggle_run11.usage.json). Среднее по всем вопросам: доля вопросов без модели в нём уже учтена.",
    "in",
    "0.0",
)
gpu_h = line(
    "Часов видеокарты в месяц",
    f"={gpu_s}*{per_month}/3600",
    "ч/мес",
    "= секунд на вопрос × вопросов в месяц / 3600",
    fmt="0.0",
)
gpu_price = line(
    "Час T4 по рыночной цене, без НДС",
    "=233.28/1.2",
    "₽/ч",
    "Оценка с запасом: цена часа V100 (g1.1) в Yandex DataSphere без НДС; T4 (gt4.1) дешевле (yandex.cloud/ru/docs/datasphere/pricing).",
    fmt="#,##0.00",
)
gpu_month = line(
    "Доля общей видеокарты в месяц",
    f"={gpu_h}*{gpu_price}",
    "₽/мес",
    "= часов × цена часа. У заказчика уже есть локальная модель и мощности (чат задачи 26.11): видеокарта делится с другими задачами.",
)
own_total = line(
    "Итого вариант «свой контур» в месяц",
    f"={gpu_month}+{cpu_srv}",
    "₽/мес",
    "= доля видеокарты + сервер агента",
    fmt="#,##0",
)
own_one = line(
    "Итого вариант «свой контур» на 1 запрос",
    f"=IF({per_month}=0,0,{own_total}/{per_month})",
    "₽",
    "= итого в месяц / вопросов в месяц",
    fmt="0.00",
)
ded_day = line(
    "Отдельный сервер с T4 только под «Свод», сутки",
    1259.92,
    "₽/сут",
    "Selectel, облачный сервер с Tesla T4, цена 2023 года (habr.com/ru/companies/selectel/news/741488/); сверить актуальную цену.",
    "in",
    "#,##0.00",
)
ded_one = line(
    "Отдельный сервер на 1 запрос (для сравнения)",
    f"=IF({per_month}=0,0,({ded_day}*30+{cpu_srv})/{per_month})",
    "₽",
    "Сервер простаивал бы почти всё время: при 4 400 вопросах в месяц видеокарта занята около 7 часов из 720.",
    fmt="0.00",
)
r += 1

section("4. Сопровождение и итог")
support = line(
    "Сопровождение: обновление регламентов, словаря, наблюдение",
    C["сопровождение_рублей_в_месяц"],
    "₽/мес",
    "Допущение: десятая часть ставки инженера. Подставьте свою оценку.",
    "in",
    "#,##0",
)
full_total = line(
    "Итого «свой контур» со сопровождением в месяц",
    f"={own_total}+{support}",
    "₽/мес",
    "= доля видеокарты + сервер агента + сопровождение",
    fmt="#,##0",
)
full_one = line(
    "Итого «свой контур» со сопровождением на 1 запрос",
    f"=IF({per_month}=0,0,{full_total}/{per_month})",
    "₽",
    "= итого со сопровождением / вопросов в месяц",
    fmt="0.00",
)
r += 1
w2[f"A{r}"] = (
    "Эффект для заказчика — на листе «Бизнес-эффект»: три сценария на его же цифрах (100–300 обращений в месяц, 30 минут – 2 часа на поиск)."
)
w2[f"A{r}"].font = font(bold=True, size=10, color=RED)
w2.merge_cells(f"A{r}:D{r}")
r += 2

section("6. Что ещё входит в эксплуатацию и почему не в рублях выше")
for label, how in [
    (
        "Почта и DION",
        "Почтовый ящик бота и учётная запись бота DION — в существующей инфраструктуре заказчика, отдельной платы нет.",
    ),
    (
        "Хранилище и журнал",
        "SQLite на сервере агента; при нескольких процессах — PostgreSQL заказчика. Срок хранения журнала задаёт политика компании (152-ФЗ).",
    ),
    (
        "Обновление регламентов",
        "Повторная загрузка из Confluence и пересчёт эмбеддингов: секунды процессора на 4 регламента, минуты на сотни.",
    ),
    (
        "Мониторинг нагрузки",
        "Заказчик просил сопоставлять нагрузку с мощностью: стенд отдаёт число вопросов, время ответа и вызовы модели; при росте нагрузки растёт только доля видеокарты.",
    ),
    (
        "Масштаб",
        f"Поиск проверен на корпусе в {EV['scale_factor']} раз больше ({format(EV['scale_clauses'], ',').replace(',', ' ')} пунктов): {EV['scale_median_ms']} мс на реплику. Сервер агента тот же; при 10× нагрузке растёт строка модели.",
    ),
]:
    w2[f"A{r}"] = label
    w2[f"A{r}"].font = font(size=10)
    w2[f"A{r}"].border = BOX
    w2.merge_cells(f"B{r}:D{r}")
    w2[f"B{r}"] = how
    w2[f"B{r}"].font = font(size=9, color="404040")
    w2[f"B{r}"].alignment = Alignment(wrap_text=True, vertical="top")
    w2.row_dimensions[r].height = 30
    r += 1
w2.freeze_panes = "A4"

# ---------------------------------------------------------------- Лист 3: бизнес-эффект
w4 = wb.create_sheet("Бизнес-эффект")
for k, v in {"A": 58, "B": 16, "C": 16, "D": 16, "E": 50}.items():
    w4.column_dimensions[k].width = v
w4["A1"] = "Бизнес-эффект «Свода» для заказчика — три сценария"
w4["A1"].font = font(bold=True, size=14)
w4["A2"] = (
    "Логика: часы сотрудников = обращения × время поиска × доля ответов сразу; часы службы качества = обращения × доля "
    "повторов × время эксперта (повтор закрывает разъяснение). Жёлтое — допущения и входы, их можно менять."
)
w4["A2"].font = font(italic=True, size=9, color="595959")
w4.merge_cells("A2:E2")
w4["A2"].alignment = Alignment(wrap_text=True)
w4.row_dimensions[2].height = 30
head(w4, 4, [("A", "В месяц"), ("B", "Осторожный"), ("C", "Базовый"), ("D", "Смелый"), ("E", "Откуда")])
SC = [ECO["сценарии"][k] for k in ("careful", "base", "bold")]
share = lambda s: EV["coverage_hybrid"] if s["доля_ответов_сразу"] == "замер" else s["доля_ответов_сразу"]
rows = [
    (
        "Обращений в месяц",
        [s["обращений_в_месяц"] for s in SC],
        "in",
        "#,##0",
        "Описание задачи на платформе: 100–300 в месяц",
    ),
    (
        "Минут на один поиск",
        [s["минут_на_поиск"] for s in SC],
        "in",
        "#,##0",
        "Описание задачи: от 30 минут до 2 часов",
    ),
    (
        "Доля, которую агент закрывает сразу",
        [share(s) for s in SC],
        "in",
        "0%",
        "Замер coverage_hybrid на 115 вопросах; осторожный — 0,5",
    ),
    (
        "Стоимость часа сотрудника, ₽",
        [s["рублей_за_час_сотрудника"] for s in SC],
        "in",
        "#,##0",
        "Допущение: полная стоимость часа",
    ),
    (
        "Доля повторных вопросов в службу качества",
        [s["доля_повторов_в_службу_качества"] for s in SC],
        "in",
        "0%",
        "Допущение: «довольно часто приходится повторно»",
    ),
    ("Минут эксперта на ответ", [C["минут_эксперта_на_ответ"]] * 3, "in", "#,##0", "Допущение"),
    ("Стоимость часа эксперта, ₽", [C["рублей_за_час_эксперта"]] * 3, "in", "#,##0", "Допущение"),
]
row = 5
for label, vals, kind, fmt, how in rows:
    w4[f"A{row}"] = label
    w4[f"A{row}"].font = font(size=10)
    w4[f"A{row}"].border = BOX
    for col, v in zip("BCD", vals, strict=False):
        (inp if kind == "in" else calc)(w4[f"{col}{row}"], v, fmt)
    w4[f"E{row}"] = how
    w4[f"E{row}"].font = font(size=9, color="404040")
    w4[f"E{row}"].border = BOX
    row += 1
calcs = [
    ("Часов возвращается сотрудникам", "={c}5*{c}6/60*{c}7", "#,##0", "= обращения × минут / 60 × доля"),
    (
        "Часов освобождается у службы качества",
        "={c}5*{c}9*{c}10/60",
        "#,##0",
        "= обращения × доля повторов × минут эксперта / 60",
    ),
    ("Эффект для сотрудников, ₽", "={c}12*{c}8", "#,##0", "= часы × стоимость часа"),
    ("Эффект для службы качества, ₽", "={c}13*{c}11", "#,##0", "= часы × стоимость часа эксперта"),
    (
        "Эффект всего, ₽",
        "={c}14+{c}15",
        "#,##0",
        "Предотвращённые ошибки не входят: их цену заказчик описывает как риск",
    ),
    (
        "Затраты: свой контур и сопровождение, ₽",
        f"='Из чего складывается'!{full_total}",
        "#,##0",
        "Лист «Из чего складывается», итог со сопровождением",
    ),
    ("Рублей эффекта на рубль затрат", "=IF({c}17=0,0,{c}16/{c}17)", "0.0", "= эффект / затраты"),
    ("Чистый эффект за год, ₽", "=12*({c}16-{c}17)", "#,##0", "= 12 × (эффект − затраты)"),
]
for label, f, fmt, how in calcs:
    w4[f"A{row}"] = label
    w4[f"A{row}"].font = font(size=10, bold=label.startswith(("Эффект всего", "Чистый")))
    w4[f"A{row}"].border = BOX
    for col in "BCD":
        calc(w4[f"{col}{row}"], f.format(c=col), fmt)
    w4[f"E{row}"] = ("Расчёт: " + how[1:].strip()) if how.startswith("=") else how  # пояснение, а не формула
    w4[f"E{row}"].font = font(size=9, color="404040")
    w4[f"E{row}"].border = BOX
    row += 1
for rr in (16, 19):
    for col in "BCD":
        w4[f"{col}{rr}"].fill = TOTAL
w4.freeze_panes = "B5"

# ---------------------------------------------------------------- Лист 4: источники
w3 = wb.create_sheet("Источники")
w3.column_dimensions["A"].width = 40
w3.column_dimensions["B"].width = 100
w3["A1"] = "Источники чисел"
w3["A1"].font = font(bold=True, size=14)
head(w3, 3, [("A", "Что"), ("B", "Источник")])
src = [
    (
        "Курс доллара 82,3130 ₽",
        "ЦБ РФ, курс на 26.11.2026: https://www.cbr.ru/scripts/XML_daily.asp?date_req=26/11/2026",
    ),
    (
        "Цена Mistral Small 3.2",
        "Mistral AI, официальный прайс: https://mistral.ai/pricing ($0,10 за 1 млн входных и $0,30 за 1 млн выходных токенов)",
    ),
    (
        "Токены и вызовы модели",
        "Репозиторий, docs/eval/llm_openrouter_mistral32.json: 115 вопросов, 79 вызовов, 59 676 и 13 549 токенов; фактическая цена OpenRouter $0,0081 за весь прогон",
    ),
    (
        "Время видеокарты на вопрос",
        "Репозиторий, docs/eval/kaggle_run11.usage.json: T-lite-it-2.1 Q4_K_M, Tesla T4, 677 с на 115 вопросов",
    ),
    (
        "Цена часа T4",
        "Yandex DataSphere, тарифы: https://yandex.cloud/ru/docs/datasphere/pricing (взята цена V100 g1.1 — с запасом против T4 gt4.1)",
    ),
    (
        "Отдельный сервер с T4",
        "Selectel, 2023: https://habr.com/ru/companies/selectel/news/741488/ (1 259,92 ₽ в сутки)",
    ),
    (
        "Нагрузка на агента",
        "Q&A с заказчиком 27.11: 100–120 вопросов в день на реальной базе; карточка задачи — до 200 в день",
    ),
    (
        "Обращения и время поиска",
        "Описание задачи на платформе: 100–300 запросов в месяц, от 30 минут до 2 часов на поиск, 50–300 человеко-часов в месяц",
    ),
    (
        f"Доля ответов сразу {round(EV['coverage_hybrid'] * 100)} %",
        "Репозиторий, docs/evidence.json (coverage_hybrid), контрольные вопросы data/golden",
    ),
    (
        "Допущения модели эффекта",
        "Репозиторий, config/economics.json: ставки часа, доля повторов, сопровождение, сотрудники — у каждого источник или пометка «допущение»",
    ),
]
for k, (a, b) in enumerate(src, 4):
    w3[f"A{k}"] = a
    w3[f"B{k}"] = b
    for col in "AB":
        w3[f"{col}{k}"].font = font(size=10)
        w3[f"{col}{k}"].alignment = Alignment(wrap_text=True, vertical="top")
        w3[f"{col}{k}"].border = BOX

for sheet in wb.worksheets:
    sheet.sheet_view.showGridLines = sheet.title == "Расчёт"
wb.save(OUT)
print("saved", OUT)
