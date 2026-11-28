"""MCP-сервер: ассистент вызывает агента как инструмент, а решение «отвечать ли» остаётся за политикой агента."""

import io
import json
import unittest

from helpers import HAVE_DOCS, make_agent
from svod import mcp


def rpc(agent, *messages):
    out = io.StringIO()
    mcp.serve(agent, io.StringIO("\n".join(json.dumps(m, ensure_ascii=False) for m in messages) + "\n"), out)
    return [json.loads(x) for x in out.getvalue().splitlines()]


@unittest.skipUnless(HAVE_DOCS, "положите регламенты .docx в data/regulations")
class McpServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.agent, cls.tmp = make_agent()

    def call(self, i, name, **args):
        return {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": name, "arguments": args}}

    def test_handshake_lists_only_tools_that_go_through_the_policy(self):
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
        note = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        got = rpc(self.agent, init, note, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual([r["id"] for r in got], [1, 2])  # на уведомление ответа нет
        self.assertEqual(got[0]["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual({t["name"] for t in got[1]["result"]["tools"]}, {"ask_regulations", "get_clause"})

    def test_question_without_unit_returns_the_clarifying_question_and_the_dialog_continues(self):
        q = "Можно ли начинать работы без подписанного договора?"
        first, second = rpc(
            self.agent,
            self.call(1, "ask_regulations", question=q, session="s1"),
            self.call(2, "ask_regulations", question="ДБРЦТ", session="s1"),
        )
        self.assertEqual(first["result"]["structuredContent"]["decision"], "clarify")
        self.assertIn("Варианты:", first["result"]["content"][0]["text"])
        data = second["result"]["structuredContent"]
        self.assertEqual((data["decision"], data["citations"][0]["id"]), ("answer", "DBRCT-PROJECT#8.4"))

    def test_clause_text_only_from_answer_sources_and_unknown_method(self):
        q = "В ДБРЦТ можно ли начинать работы без подписанного договора?"
        early, answer, clause, unknown = rpc(
            self.agent,
            self.call(1, "get_clause", id="DBRCT-PROJECT#8.4"),  # id предсказуем, но в ответах его ещё не было
            self.call(2, "ask_regulations", question=q, session="s2"),
            self.call(3, "get_clause", id="DBRCT-PROJECT#8.4"),
            {"jsonrpc": "2.0", "id": 4, "method": "resources/list"},
        )
        self.assertTrue(early["result"]["isError"])
        self.assertNotIn("гарантийного письма", early["result"]["content"][0]["text"])
        self.assertEqual(answer["result"]["structuredContent"]["citations"][0]["id"], "DBRCT-PROJECT#8.4")
        self.assertIn("гарантийного письма", clause["result"]["content"][0]["text"])
        self.assertEqual(unknown["error"]["code"], -32601)
