"""Сверка чисел в документах с docs/evidence.json. Запуск из корня: python3 scripts/check_numbers.py [--fix]

Число в тексте пишется с меткой `<!--ev:ключ-->значение<!--/ev-->`. На GitHub метка не видна, а скрипт находит
каждое такое число и сравнивает со значением в evidence.json. После нового прогона `--fix` обновляет все документы
разом. Код возврата 1 — есть расхождения или неизвестные ключи.
"""

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RE_EV = re.compile(r"<!--ev:([a-z0-9_]+)-->(.*?)<!--/ev-->", re.S)


def show(v):
    """Число так, как оно пишется в русском тексте: десятичная запятая."""
    return str(v).replace(".", ",") if isinstance(v, float) else str(v)


def main():
    fix = "--fix" in sys.argv
    ev = {k: show(x["v"]) for k, x in json.loads((ROOT / "docs" / "evidence.json").read_text("utf-8")).items()}
    texts = list(ROOT.glob("*.md")) + list((ROOT / "docs").rglob("*.md"))
    problems, marks = [], 0
    for p in texts:
        text = p.read_text("utf-8")

        def sync(m, p=p):
            key, old = m.group(1), m.group(2).strip()
            if key not in ev:
                problems.append(f"{p.relative_to(ROOT)}: неизвестный ключ «{key}»")
            elif old != ev[key] and not fix:
                problems.append(f"{p.relative_to(ROOT)}: {key} = {old}, в evidence.json {ev[key]}")
            return f"<!--ev:{key}-->{ev.get(key, old) if fix else old}<!--/ev-->"

        new = RE_EV.sub(sync, text)
        marks += len(RE_EV.findall(text))
        if fix and new != text:
            p.write_text(new, "utf-8")
    for line in problems:
        print(line)
    print(f"файлов: {len(texts)}, чисел с меткой: {marks}, расхождений: {len(problems)}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
