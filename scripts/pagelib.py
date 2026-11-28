"""Общие части сборщиков страницы проекта и презентации: числа, шрифты, таблица требований, проверки текста.

Модуль не импортирует агента — его читают и сборщики, и тест страницы.

Числа. В шаблонах нет ни одного числа из прогонов: стоит метка `{{ev:ключ}}`, и сборщик подставляет значение из
docs/evidence.json. Неизвестный ключ останавливает сборку. Подставленное значение помечается `data-ev="ключ"`,
чтобы тест мог сверить собранный файл с evidence.json. После вертикальной черты можно указать вид:
`pct` — доля в процентах (0.67 → 67), `pct1` — то же с одним знаком (0.065 → 6,5), `none` — «ни одного» вместо нуля.
`{{evraw:ключ}}` подставляет то же значение без обёртки — для атрибутов и сценариев.
"""

from __future__ import annotations

import base64
import html
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
FONT_DIR = DOCS / "assets" / "fonts"
NBSP = " "

# Обещания, которые нельзя подтвердить числом: на странице и в презентации их быть не должно.
# Запись — (как назвать в сообщении, шаблон); шаблон применяется к тексту в нижнем регистре, «ё» заменена на «е».
BANNED = [
    ("не ошибается", r"не ошиба(ет|ют)ся"),
    ("никогда не выдумывает", r"никогда не выдумыва"),
    ("100 % точность", r"100\s*%\s*точност"),
    ("гарантирует", r"гарантиру(ет|ют|ем)"),
    ("готов к промышленной эксплуатации", r"готов\w* к промышленной эксплуатации"),
    ("заменяет службу качества", r"замен(яет|ит|яют) службу качества"),
    ("внедрён", r"внедрен(а|о|ы)?(?![а-я])"),
    ("лучше всех", r"лучше всех"),
]

# (файл, семейство, начертание, насыщенность, диапазон символов) — подмножества Fontsource, лицензия OFL 1.1
_CYR = "U+0301,U+0400-045F,U+0490-0491,U+04B0-04B1,U+2116"
_LAT = "U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+2000-206F,U+20AC,U+2122,U+2191,U+2193,U+2212,U+2215"
# Страница и презентация — в шрифте шаблона заказчика, Arial. Arimo — открытый шрифт с метриками Arial: там, где Arial
# нет (Linux, печать PDF), текст ложится так же. Manrope и Playfair в этой папке остаются для интерфейса стенда.
FONTS = [
    ("arimo-cyrillic-wght-normal.woff2", "Arimo", "normal", "400 700", _CYR),
    ("arimo-latin-wght-normal.woff2", "Arimo", "normal", "400 700", _LAT),
]
IMG_DIR = DOCS / "assets" / "img"


def evidence():
    """Значения из docs/evidence.json: ключ -> число."""
    raw = json.loads((DOCS / "evidence.json").read_text("utf-8"))
    return {k: x["v"] for k, x in raw.items() if isinstance(x, dict) and "v" in x}


def fmt(value, kind=""):
    """Число так, как его пишут по-русски: десятичная запятая, неразрывный пробел между разрядами."""
    if kind == "none" and value == 0:
        return "ни одного"
    if kind == "pct":
        value = round(value * 100)
    elif kind == "pct1":
        value = round(value * 100, 1)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, float) and value.is_integer() and kind in ("pct", "pct1"):
        value = int(value)
    if isinstance(value, int):
        return f"{value:,}".replace(",", NBSP) if abs(value) >= 10000 else str(value)
    return f"{value:.10g}".replace(".", ",")


RE_EV = re.compile(r"\{\{(ev|evraw):([a-z0-9_]+)(?:\|([a-z0-9]+))?\}\}")


def fill(text, ev):
    """Подставить числа в шаблон. Неизвестный ключ — ошибка сборки, а не пустое место на странице."""

    def sub(m):
        form, key, kind = m.group(1), m.group(2), m.group(3) or ""
        if key not in ev:
            raise KeyError(f"в docs/evidence.json нет ключа «{key}» — запустите scripts/evidence.py")
        value = html.escape(fmt(ev[key], kind))
        if form == "evraw":
            return value
        return f'<span data-ev="{key}"' + (f' data-f="{kind}"' if kind else "") + f">{value}</span>"

    return RE_EV.sub(sub, text)


def used_keys(text):
    return sorted({m.group(2) for m in RE_EV.finditer(text)})


def font_css():
    """@font-face со шрифтами внутри файла: страница открывается с диска и в закрытом контуре без единого запроса."""
    out = []
    for name, family, style, weight, urange in FONTS:
        data = base64.b64encode((FONT_DIR / name).read_bytes()).decode("ascii")
        out.append(
            f'@font-face{{font-family:"{family}";font-style:{style};font-weight:{weight};font-display:swap;'
            f'src:url(data:font/woff2;base64,{data}) format("woff2");unicode-range:{urange}}}'
        )
    return "\n".join(out)


def images(page):
    """{{img:имя}} → data:image/webp из docs/assets/img: иллюстрации внутри файла, как и шрифты."""

    def one(m):
        data = base64.b64encode((IMG_DIR / f"{m.group(1)}.webp").read_bytes()).decode("ascii")
        return f"data:image/webp;base64,{data}"

    return re.sub(r"\{\{img:([a-z0-9-]+)\}\}", one, page)


def md_inline(text):
    """Разметка внутри ячейки таблицы: `код`, **полужирный**, [ссылка](адрес). Остальное экранируется."""
    out, pos = [], 0
    for m in re.finditer(r"`([^`]+)`|\*\*([^*]+)\*\*|\[([^\]]+)\]\(([^)\s]+)\)", text):
        out.append(html.escape(text[pos : m.start()]))
        if m.group(1) is not None:
            out.append(f"<code>{html.escape(m.group(1))}</code>")
        elif m.group(2) is not None:
            out.append(f"<b>{html.escape(m.group(2))}</b>")
        else:
            out.append(f'<a href="{html.escape(m.group(4), quote=True)}">{html.escape(m.group(3))}</a>')
        pos = m.end()
    out.append(html.escape(text[pos:]))
    return "".join(out)


def md_table(path, first="№"):
    """Первая таблица Markdown, заголовок которой начинается с `first`: список словарей «столбец -> ячейка»."""
    cells = lambda line: [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", line.strip().strip("|"))]
    lines = Path(path).read_text("utf-8").splitlines()
    for i, line in enumerate(lines):
        if line.lstrip().startswith("|") and cells(line)[0] == first and i + 1 < len(lines):
            head, rows = cells(line), []
            for row in lines[i + 2 :]:
                if not row.lstrip().startswith("|"):
                    break
                vals = cells(row)
                if len(vals) != len(head):
                    raise ValueError(f"{path}: в строке «{vals[0]}» столбцов {len(vals)}, а в заголовке {len(head)}")
                rows.append(dict(zip(head, vals, strict=True)))
            return rows
    raise ValueError(f"{path}: не найдена таблица с первым столбцом «{first}»")


def banned_in(text):
    """Запрещённые формулировки, найденные в тексте (без учёта регистра и разметки)."""
    low = re.sub(r"<[^>]+>", " ", text).lower().replace(NBSP, " ").replace("ё", "е")
    return [name for name, rx in BANNED if re.search(r"(?<![а-яa-z])(?:" + rx + ")", low)]


def external_resources(page):
    """Адреса http(s), с которых страница что-то загружает: сценарии, стили, шрифты, картинки. Обычные ссылки не в счёт."""
    found = re.findall(
        r"""<(?:script|img|iframe|source|video|audio|embed)\b[^>]*?\bsrc\s*=\s*["'](https?:[^"']+)""", page, re.I
    )
    for tag in re.findall(r"<link\b[^>]*>", page, re.I):
        if re.search(
            r"""\brel\s*=\s*["'](?:stylesheet|preload|icon|preconnect|dns-prefetch|modulepreload)""", tag, re.I
        ):
            found += re.findall(r"""\bhref\s*=\s*["'](https?:[^"']+)""", tag, re.I)
    found += re.findall(r"""url\(\s*["']?(https?:[^"')\s]+)""", page, re.I)
    found += re.findall(r"""@import\s+["'](https?:[^"']+)""", page, re.I)
    return found


def visible_text(page):
    """Текст страницы без стилей, сценариев и встроенных данных — для проверки формулировок."""
    page = re.sub(r"<style\b.*?</style>|<script\b.*?</script>", " ", page, flags=re.S | re.I)
    return html.unescape(re.sub(r"<[^>]+>", " ", page))


_SHORT = "в|во|на|и|с|со|к|ко|по|из|не|ни|а|о|об|у|за|от|до|для|под|над|при|без|или|но|же|ли|бы|то|как|что|чем|где"
RE_SHORT = re.compile(rf"(?<![А-Яа-яЁё\-])({_SHORT})[ \n]+(?=[«А-Яа-яЁё0-9{{])", re.I)


def typography(text):
    """Неразрывный пробел перед тире и после коротких слов: строка не начинается с тире и не кончается предлогом.

    Применяется к шаблону до подстановки данных: записанные ответы агента остаются такими, как он их дал.
    """
    text = text.replace(" — ", NBSP + "— ")
    return RE_SHORT.sub(lambda m: m.group(1) + NBSP, text)


def json_blob(data):
    """JSON для вставки в <script>: закрывающий тег внутри строки не обрывает сценарий."""
    return json.dumps(data, ensure_ascii=False).replace("</", "<\\/")


def pdf_pages(path):
    """Число страниц PDF по корню дерева страниц — без сторонних библиотек."""
    data = Path(path).read_bytes()
    counts = [int(n) for n in re.findall(rb"/Type\s*/Pages\b[^>]*?/Count\s+(\d+)", data, re.S)]
    counts += [int(n) for n in re.findall(rb"/Count\s+(\d+)[^>]*?/Type\s*/Pages\b", data, re.S)]
    return max(counts) if counts else len(re.findall(rb"/Type\s*/Page\b(?!s)", data))
