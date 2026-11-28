"""Учебный комплект: два синтетических регламента, чтобы запустить стенд и тесты без документов заказчика.

  python3 scripts/make_demo.py            →  data/demo/*.docx и config/demo_registry.json
  SVOD_REGISTRY=config/demo_registry.json PYTHONPATH=src python3 -m svod ingest data/demo
  SVOD_REGISTRY=config/demo_registry.json PYTHONPATH=src python3 -m svod serve

Тексты выдуманы: два отдела описывают один процесс с разными сроками и ответственными — ровно та ситуация,
в которой агент обязан спросить подразделение.
"""

import json
import sys
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parent.parent
W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
DOCS = {
    "Закупки отдела снабжения.docx": [
        "Закупки отдела снабжения",
        "1. Заявка на закупку",
        "1.1. Заявку на закупку создаёт Инициатор закупки (ИЗ) в учётной системе.",
        "1.2. Заявка должна быть подана не менее чем за 5 рабочих дней до нужной даты поставки.",
        "1.3. Закупка без согласованной заявки запрещена. Исключение – письменное распоряжение директора.",
        "2. Согласование",
        "2.1. За согласование заявки отвечает Руководитель отдела снабжения.",
        "2.2. Срок согласования заявки – 2 рабочих дня.",
    ],
    "Закупки отдела эксплуатации.docx": [
        "Закупки отдела эксплуатации",
        "1. Заявка на закупку",
        "1.1. Заявку на закупку создаёт Главный инженер в учётной системе.",
        "1.2. Заявка должна быть подана за 2 недели до нужной даты поставки.",
        "1.3. Закупка без согласованной заявки запрещена.",
        "2. Согласование",
        "2.1. За согласование заявки отвечает Финансовый контролёр.",
        "2.2. Срок согласования заявки – 3 рабочих дня.",
    ],
}
REGISTRY = {
    "units": {
        "СНАБ": {"name": "Отдел снабжения", "aliases": ["снабжени"]},
        "ЭКСП": {"name": "Отдел эксплуатации", "aliases": ["эксплуатаци"]},
    },
    "documents": [
        {
            "id": "SUPPLY",
            "match": "отдела снабжения",
            "title": "Закупки отдела снабжения",
            "unit": "СНАБ",
            "process": "закупка",
        },
        {
            "id": "OPS",
            "match": "отдела эксплуатации",
            "title": "Закупки отдела эксплуатации",
            "unit": "ЭКСП",
            "process": "закупка",
        },
    ],
}


def write_docx(path, paragraphs):
    body = "".join(f'<w:p><w:r><w:t xml:space="preserve">{escape(p)}</w:t></w:r></w:p>' for p in paragraphs)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
        )
        z.writestr(
            "word/document.xml",
            f'<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>',
        )


def make(folder):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    for name, paragraphs in DOCS.items():
        write_docx(folder / name, paragraphs)
    return REGISTRY


def main():
    make(ROOT / "data" / "demo")
    (ROOT / "config" / "demo_registry.json").write_text(
        json.dumps(REGISTRY, ensure_ascii=False, indent=1) + "\n", "utf-8"
    )
    print("data/demo: документов", len(DOCS), "— реестр config/demo_registry.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
