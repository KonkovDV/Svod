"""Свод — агент ответов по регламентам: норма и практика применения.

Ядро работает на стандартной библиотеке Python. Модель подключается отдельно (SVOD_LLM_URL)
и ничего не решает: решения принимает политика в agent.py, а текст модели проходит
независимую проверку в verify.py. Смысловой поиск включается, если посчитаны векторы (`svod embed`).
"""

import json
import os
from pathlib import Path

ROOT = Path(os.environ.get("SVOD_HOME", ".")).resolve()
VAR = ROOT / "var"


def cfg():
    """Настройки из config/settings.json. SVOD_QUALITY_SLA_HOURS — срок ответа службы качества для стенда:
    демо-обращения не должны стать просроченными, пока жюри проверяет стенд."""
    c = json.loads((ROOT / "config" / "settings.json").read_text("utf-8"))
    if os.environ.get("SVOD_QUALITY_SLA_HOURS", "").strip().isdigit():
        c["quality_sla_hours"] = int(os.environ["SVOD_QUALITY_SLA_HOURS"])
    return c


def registry():
    """Реестр подразделений и паспортов документов. SVOD_REGISTRY — другой файл реестра (учебный комплект)."""
    path = os.environ.get("SVOD_REGISTRY") or ROOT / "config" / "registry.json"
    return json.loads(Path(path).read_text("utf-8"))


def dense_index(c, data):
    """Модель эмбеддингов и векторы пунктов, если они посчитаны для этой версии корпуса."""
    meta = VAR / "dense.json"
    if os.environ.get("SVOD_NO_DENSE"):  # принудительно только BM25: сравнение режимов и стенд без пакетов
        return None, None
    if not meta.exists() or json.loads(meta.read_text("utf-8")).get("corpus_sha") != data["corpus_sha"]:
        return None, None
    from . import dense

    model = dense.load(ROOT / c.get("dense_model", "models/multilingual-e5-small"), c)
    if model is None:
        return None, None
    import numpy as np

    return model, np.load(VAR / "dense.npy")


def official_glossary():
    """Глоссарий заказчика (config/glossary.json). Идёт первым: расшифровка службы качества главнее найденной в тексте."""
    gl = ROOT / "config" / "glossary.json"
    return (
        [dict(g, clause=None, source="глоссарий заказчика") for g in json.loads(gl.read_text("utf-8"))]
        if gl.exists()
        else []
    )


def build_index(data, c):
    from .search import Index

    ix = Index(
        data["clauses"],
        official_glossary() + data["glossary"],
        c.get("synonyms", []),
        *dense_index(c, data),
        aliases=c.get("aliases", []),
        spell=c.get("spell", True),
    )
    ix.corpus_sha = data.get("corpus_sha")  # версия выгрузки регламентов — для /health и журнала
    return ix


def build(check=True):
    """Собрать агента из var/index.json и var/svod.db; проверить, не устарели ли разъяснения."""
    from . import loop
    from .agent import Agent
    from .store import Store

    data, c = json.loads((VAR / "index.json").read_text("utf-8")), cfg()
    ix = build_index(data, c)
    db = Store(str(VAR / "svod.db"))
    if check:
        loop.check_stale(db, c, ix)  # разъяснения, привязанные к изменившимся пунктам, — на перепроверку
        loop.recall(db, c, ix)  # сотрудники, получившие ответ по изменившемуся пункту, — уведомление
    dr = ROOT / "data" / "directory.json"  # имитация справочника сотрудников (п. 14 ответов организаторов)
    return Agent(ix, db, c, with_sources(registry(), data), json.loads(dr.read_text("utf-8")) if dr.exists() else {})


def with_sources(reg, data):
    """Реестр, дополненный паспортами из индекса: ссылка на страницу Confluence, версия и дата изменения.

    Документ, найденный в Confluence по метке подразделения, но не описанный в реестре, тоже попадает в базу агента.
    """
    found = {d["id"]: d for d in data.get("documents", [])}
    if not found:
        return reg
    docs = [dict(d, **{k: v for k, v in found.pop(d["id"], {}).items() if v}) for d in reg["documents"]]
    docs += [dict(d, match=d["title"], status="действует", access=["*"]) for d in found.values()]
    return dict(reg, documents=docs)
