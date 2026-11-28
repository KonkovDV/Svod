"""MCP-сервер «Свода» (Model Context Protocol, stdio): корпоративный ассистент вызывает агента как инструмент.

Контракт. Наружу отдаются два инструмента, оба проходят ту же политику, что веб-чат и DION:
  - ask_regulations(question, session?) — ответ агента: решение (ответ, уточнение, письмо в службу качества), текст
    и источники. Отвечать ли, уточнять или писать в службу качества, решает код агента, а не вызывающая модель;
  - get_clause(id) — текст пункта по id из источников ответа. Пункт, которого не было в источниках ответов этого
    подключения, не отдаётся: иначе по предсказуемым id читались бы документы, закрытые правами доступа.
Поиска по пунктам в обход политики нет: иначе внешняя модель отвечала бы правилом одного подразделения без уточнения.
Протокол — JSON-RPC 2.0 построчно через stdin и stdout. Запуск: `python -m svod mcp`.
"""

from __future__ import annotations

import json
import sys

VERSION = "2025-06-18"
TOOLS = [
    {
        "name": "ask_regulations",
        "description": (
            "Ответ на вопрос сотрудника по внутренним регламентам компании — только по пунктам регламентов, со ссылками. "
            "Если правило зависит от подразделения или случая, инструмент вернёт уточняющий вопрос с вариантами: "
            "передайте его человеку и отправьте его ответ следующим вызовом с тем же session. Если ответа в регламентах "
            "нет, вопрос уходит в службу качества — не отвечайте за неё из общих знаний."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "вопрос или ответ на уточнение, как написал сотрудник"},
                "session": {"type": "string", "description": "один и тот же для всего диалога"},
            },
            "required": ["question"],
        },
    },
    {
        "name": "get_clause",
        "description": "Полный текст пункта регламента по id из источников ответа (например, «DBRCT-PROJECT#8.4»).",
        "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
    },
]


def _text(r):
    lines = [r["text"]]
    if r.get("options"):
        lines.append("Варианты: " + "; ".join(f"{i}. {o}" for i, o in enumerate(r["options"], 1)))
    if r.get("citations"):
        lines.append("Источники: " + "; ".join(f"{c['doc']}, {c['ref']} [{c['id']}]" for c in r["citations"]))
    return "\n\n".join(lines)


def handle(agent, msg, seen=None):
    """Ответ на одно сообщение JSON-RPC или None (уведомление ответа не требует).

    seen — id пунктов из источников ответов этого подключения: только их отдаёт get_clause.
    """
    seen = set() if seen is None else seen
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None:
        return None
    ok = lambda result: {"jsonrpc": "2.0", "id": mid, "result": result}
    if method == "initialize":
        return ok(
            {
                "protocolVersion": params.get("protocolVersion") or VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "svod", "title": "Свод — ответы по регламентам", "version": "1.0"},
                "instructions": "Отвечайте сотруднику только тем, что вернул ask_regulations; источник — обязательно.",
            }
        )
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": TOOLS})
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        if name == "ask_regulations" and isinstance(args.get("question"), str) and args["question"].strip():
            sid = "mcp-" + str(args.get("session") or "default")[:60]
            r = agent.handle(sid, "", args["question"][:1000])
            data = {
                "decision": r["decision"],
                "text": r["text"],
                "options": r.get("options", []),
                "citations": [{k: c.get(k) for k in ("id", "doc", "ref", "unit")} for c in r.get("citations", [])],
                "ticket": r.get("ticket"),
            }
            seen.update(c["id"] for c in data["citations"] if c.get("id"))
            return ok({"content": [{"type": "text", "text": _text(r)}], "structuredContent": data, "isError": False})
        if name == "get_clause":
            cid = str(args.get("id", ""))
            c = agent.ix.by_id.get(cid) if cid in seen else None
            if c:
                text = f"{c['doc_title']}, {c['ref']} ({agent.name(c['unit'])}):\n{c['text']}"
                return ok({"content": [{"type": "text", "text": text}], "isError": False})
            why = "Пункт отдаётся только из источников ответа: сначала задайте вопрос через ask_regulations."
            return ok({"content": [{"type": "text", "text": why}], "isError": True})
        return {
            "jsonrpc": "2.0",
            "id": mid,
            "error": {"code": -32602, "message": "неизвестный инструмент или аргументы"},
        }
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"метод не поддерживается: {method}"}}


def serve(agent, inp=None, out=None):
    """Цикл stdio: одно сообщение JSON-RPC на строку. Журнал и письма — как у веб-чата."""
    inp, out, seen = inp or sys.stdin, out or sys.stdout, set()
    for line in inp:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "не JSON"}}
        else:
            reply = handle(agent, msg, seen) if isinstance(msg, dict) else None
        if reply is not None:
            out.write(json.dumps(reply, ensure_ascii=False) + "\n")
            out.flush()
