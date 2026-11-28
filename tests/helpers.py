"""Общая подготовка тестов: агент на регламентах задачи во временной папке."""

import os
import tempfile
from pathlib import Path

# тесты детерминированы: только BM25, независимо от наличия модели эмбеддингов
os.environ.setdefault("SVOD_NO_DENSE", "1")
os.environ.setdefault("SVOD_NO_RERANK", "1")  # и без реранкера: его проверяет свой тест с подставной моделью

import svod
from svod import loop
from svod.agent import Agent
from svod.ingest import ingest
from svod.store import Store

DOCS = Path("data/regulations")
HAVE_DOCS = bool(list(DOCS.glob("*.docx")))


def make_agent():
    tmp = Path(tempfile.mkdtemp())
    loop.VAR = tmp  # письма и база теста не трогают рабочий var/
    data, missing = ingest(DOCS, svod.registry(), tmp / "index.json")
    assert not missing, missing
    # лимиты проверяет отдельный тест; кэш пересказов — тоже (test_economy): подставная модель отвечает по-разному
    # на один и тот же вопрос, и тест ждёт её вызова
    c = dict(svod.cfg(), max_tickets_per_hour=10**6, max_questions_per_minute=10**6, retell_cache=False)
    agent = Agent(svod.build_index(data, c), Store(str(tmp / "t.db")), c, svod.registry())  # индекс — как на стенде
    return agent, tmp
