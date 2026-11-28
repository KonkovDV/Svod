"""Данные стенда: резервная копия на ходу и срок хранения журнала с адресами сотрудников."""

import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from svod import loop
from svod.store import Store


class Backup(unittest.TestCase):
    def test_backup_copies_notes_while_the_base_is_open_and_keeps_the_last_copies(self):
        tmp = Path(tempfile.mkdtemp())
        db = Store(str(tmp / "svod.db"))
        db.q("insert into notes(ts, question, answer) values(?,?,?)", time.time(), "Кто согласует смету?", "SS")
        paths = []
        for _ in range(3):
            paths.append(db.backup(tmp / "backup", keep=2))
            time.sleep(0.01)
        left = sorted((tmp / "backup").glob("svod-*.db"))
        self.assertEqual(len(left), 2)  # самая старая копия удалена
        self.assertEqual(left[-1], paths[-1])
        copy = sqlite3.connect(str(left[-1]))
        try:
            self.assertEqual(copy.execute("select answer from notes").fetchone()[0], "SS")
        finally:
            copy.close()
        db.db.close()

    def test_journal_older_than_retention_is_removed_and_old_tickets_lose_the_address(self):
        db, now = Store(":memory:"), time.time()
        for ts, q in ((now - 30 * 86400, "старый вопрос"), (now, "свежий вопрос")):
            db.q(
                "insert into events(ts, session, user, question, decision) values(?,?,?,?,?)",
                ts,
                "s",
                "a@x.ru",
                q,
                "answer",
            )
        old = now - 30 * 86400
        db.q(
            "insert into tickets(id, ts, kind, session, user, question) values(?,?,?,?,?,?)",
            "Q-1",
            old,
            "gap",
            "s",
            "a@x.ru",
            "вопрос",
        )
        db.q("insert into notes(ts, question, answer) values(?,?,?)", now - 30 * 86400, "вопрос", "ответ")
        self.assertEqual(loop.purge(db, {"retention_days": 0}), {"events": 0, "tickets": 0})  # 0 — хранить всё
        self.assertEqual(loop.purge(db, {"retention_days": 7}), {"events": 1, "tickets": 1})
        self.assertEqual([r["question"] for r in db.all("select question from events")], ["свежий вопрос"])
        self.assertEqual(db.one("select user, session from tickets"), {"user": "", "session": ""})
        self.assertEqual(db.one("select count(*) n from notes")["n"], 1)  # база знаний остаётся
