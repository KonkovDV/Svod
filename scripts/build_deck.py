"""Собрать docs/deck/index.html — презентацию из двенадцати слайдов — из тех же данных, что и страница проекта.

Запуск из корня проекта:  python3 scripts/build_deck.py [--stand адрес] [--repo адрес] [--pdf]

Слайд — утверждение в заголовке и доказательство под ним. Числа подставляются из docs/evidence.json по меткам
`{{ev:ключ}}`; диалог, письма переписки, абляция, сравнение с типовым RAG и радар берутся из прогона настоящего
агента (scripts/build_page.py: record). `--pdf` печатает docs/deck/svod-deck.pdf: по слайду на страницу 1280×720,
с фоном; для печати нужны Node.js и Playwright (scripts/print_deck.js).
"""

import argparse
import html
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

import build_page
import pagelib

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "deck"
SENT = "письмо отправлено службе качества, сотрудник в копии"


def cut(text, n):
    text = " ".join(text.split()) if "\n" not in text else text.strip()
    return text if len(text) <= n else text[:n].rsplit(" ", 1)[0] + "…"


def answer_parts(question, text):
    """Ответ агента по частям для слайда сценария 1: коротко, источник, «Учтите также», вне регламентов."""
    part = lambda head: text.split(head, 1)[1].split("\n\n", 1)[0].strip() if head in text else ""
    items = lambda block: [x.lstrip("• ").strip() for x in block.splitlines() if x.startswith("•")]
    outside = text.split("Вне регламентов, к сведению", 1)[1] if "Вне регламентов, к сведению" in text else ""
    return {
        "q": question,
        "unit": part("Подразделение:").rstrip("."),
        "short": part("Коротко:"),
        "source": part("Источник:").replace("[1] ", "").rstrip("."),
        "also": [cut(x, 170) for x in items(part("Учтите также:"))][:2],
        "outside": [cut(x, 200) for x in items(outside.split("\n", 1)[1] if "\n" in outside else "")][:1],
    }


def deck_data(data):
    """Из записи сценариев — только то, что показывают слайды."""
    sc = [s["events"] for s in data["scenarios"]]
    cases = []
    for i, events in enumerate(sc[:3]):
        chain = []
        for e in events:
            if e["type"] == "mail" and e.get("verdict") and "mail" not in chain:
                chain.append("mail")
            if e["type"] == "agent" and (not chain or chain[-1] != e["decision"]):
                chain.append(e["decision"])
        first = next(e["text"] for e in events if e["type"] == "user")
        cases.append({"q": first, "chain": chain[: 2 if i == 0 else 4]})
    dialog = [
        {"type": e["type"], "text": e["text"], "decision": e.get("decision"), "options": e.get("options") or []}
        for e in sc[1]
        if e["type"] in ("user", "agent")
    ][:6]
    letters = [
        {"title": e["title"], "head": e["head"], "body": cut(e["body"], 520), "verdict": e.get("verdict") or SENT}
        for e in sc[2]
        if e["type"] == "mail"
    ][:5]
    final = next((i for i, x in enumerate(letters) if "сохранено" in x["verdict"]), 0)
    practice = next(
        (
            cut(e["text"][e["text"].index("Практика применения") :], 380)
            for e in reversed(sc[3])
            if e["type"] == "agent" and "Практика применения" in e["text"]
        ),
        "",
    )
    edition = next((cut(e["body"], 380) for e in sc[4] if e["type"] == "mail" and "до публикации" in e["title"]), "")
    first_q = next(e["text"] for e in sc[0] if e["type"] == "user")
    first_a = next(e["text"] for e in sc[0] if e["type"] == "agent")
    return {
        "answer": answer_parts(first_q, first_a),
        "cases": cases,
        "dialog": dialog,
        "letters": letters,
        "final_letter": final,
        "practice": practice,
        "edition": edition,
        "ablation": data["ablation"],
        "baseline": data["baseline"],
        "rag_examples": data["rag_examples"],
        "radar": data["radar"][:5],
        "q_total": data["ev"]["q_total"],
        "built": data["built"],
    }


def link(url, stub):
    if not url:
        return f"<b>{html.escape(stub)}</b>"
    host = urlparse(url).netloc + urlparse(url).path.rstrip("/")
    return f'<a href="{html.escape(url, quote=True)}">{html.escape(host or url)}</a>'


def main(argv=None):
    p = argparse.ArgumentParser(description="Собрать презентацию docs/deck/index.html")
    p.add_argument("--stand", default="", help="адрес стенда для последнего слайда")
    p.add_argument("--repo", default="https://github.com/KonkovDV/Svod", help="адрес репозитория для последнего слайда")
    p.add_argument("--pdf", action="store_true", help="напечатать docs/deck/svod-deck.pdf (нужны Node.js и Playwright)")
    args = p.parse_args(argv)
    ev = pagelib.evidence()
    data = deck_data(build_page.record())
    template = (ROOT / "scripts" / "deck_template.html").read_text("utf-8")
    page = build_page.assemble(
        template,
        data,
        ev,
        {
            "<!--STAND-->": link(args.stand, "адрес — в описании решения"),
            "<!--REPO-->": link(args.repo, "ссылка — в описании решения"),
        },
    )
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "index.html").write_text(page, "utf-8")
    slides = len(re.findall(r'<section class="s[" ]', page))
    print(
        f"docs/deck/index.html: слайдов {slides}, писем {len(data['letters'])}, реплик диалога {len(data['dialog'])}, "
        f"чисел из evidence.json {len(pagelib.used_keys(template))}, {len(page) // 1024} КБ"
    )
    if args.pdf:
        pdf = OUT / "svod-deck.pdf"
        subprocess.run(["node", str(ROOT / "scripts" / "print_deck.js"), str(OUT / "index.html"), str(pdf)], check=True)
        pages = pagelib.pdf_pages(pdf)
        if pages != slides:
            raise SystemExit(f"в PDF страниц {pages}, а слайдов {slides}")
        print(f"docs/deck/svod-deck.pdf: страниц {pages}, {pdf.stat().st_size // 1024} КБ")
    return 0


if __name__ == "__main__":
    sys.exit(main())
