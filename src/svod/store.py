"""SQLite: сессии, журнал, обращения в службу качества, разъяснения (практика), проверки ответов, уведомления."""

import contextlib
import json
import sqlite3
import threading
import time

SCHEMA = """
create table if not exists sessions(id text primary key, state text);
create table if not exists events(id integer primary key autoincrement, ts real, session text, user text, question text,
  decision text, unit text, citations text, coverage real, ms integer, ticket text, mode text, answer text);
create table if not exists tickets(id text primary key, ts real, kind text, session text, user text, question text,
  unit text, reason text, found text, status text, msgid text, answered real, note integer);
create table if not exists notes(id integer primary key autoincrement, ts real, question text, answer text, unit text,
  clauses text, shas text, author text, ticket text, status text default 'active', uses integer default 0,
  proposed integer default 0);
create table if not exists reviews(event integer primary key, ts real, verdict text, comment text);
create table if not exists notices(session text, ts real, text text);
create table if not exists feedback(event integer primary key, ts real, useful integer);
create table if not exists mail_log(msgid text primary key, ticket text, verdict text, ts real);
create table if not exists hints(id integer primary key autoincrement, ts real, question text, clause text, unit text,
  user text);
create table if not exists retells(key text primary key, ts real, question text, unit text, ids text, model text,
  output text, hits integer default 0);
create index if not exists events_ts on events(ts);
create index if not exists events_session on events(session, ts);
create index if not exists tickets_ts on tickets(ts);
create index if not exists tickets_session on tickets(session, ts);
"""


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=15)
        self.db.row_factory = sqlite3.Row
        self.db.execute("pragma journal_mode=wal")  # читатели не ждут писателя; база переживает сбой посреди записи
        self.lock = threading.RLock()
        self.db.executescript(SCHEMA)
        # База старой сборки дополняется колонками на месте; «такая колонка уже есть» — не ошибка.
        for ddl in (
            "tickets add column askers text default '[]'",  # кто ещё задал вопрос, пока он ждёт ответа
            "tickets add column receipt text",  # Message-ID письма-подтверждения: ответ на него правит разъяснение
            "tickets add column interim integer default 0",  # промежуточных ответов («взяли в работу») в переписке
            "tickets add column experts text default '[]'",  # кого служба качества подключила к переписке
            "tickets add column pending integer",  # разъяснение в карантине: ждёт подтверждения
            "notes add column link text default 'auto'",  # explicit — служба качества сама назвала пункт
            "events add column shas text",  # хеши процитированных пунктов: отзыв устаревших ответов
            "events add column recalled integer default 0",
            "events add column trace text",  # ход рассуждения: ответ можно разобрать при аудите
            "events add column flags text default '[]'",  # отметки хода для аналитики: confirm, multi, practice_first…
            "events add column demo integer default 0",  # демонстрационная история: в показателях считается отдельно
            "tickets add column reminded real",  # когда службе качества напомнили о вопросе без ответа
            "events add column llm text",  # расход модели на реплику: вызовы, токены, $; пересказы из кэша (llm.end_turn)
        ):
            with contextlib.suppress(sqlite3.OperationalError):
                self.db.execute("alter table " + ddl)

    def backup(self, folder, keep=14):
        """Копия базы на ходу (sqlite3 backup API: стенд не останавливается) в folder/svod-ГГГГММДД-ЧЧММСС.db.

        Хранится keep последних копий. Путь к новой копии — в ответе. Восстановление: остановить стенд и положить
        копию на место var/svod.db.
        """
        import pathlib

        folder = pathlib.Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"svod-{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}.db"
        dst = sqlite3.connect(str(path))
        try:
            with self.lock:
                self.db.backup(dst)
        finally:
            dst.close()
        for old in sorted(folder.glob("svod-*.db"))[:-keep] if keep > 0 else []:
            old.unlink()
        return path

    def q(self, sql, *a):
        """Изменение данных. Возвращает курсор ради lastrowid; строки читают all() и one() — под той же блокировкой."""
        with self.lock:
            cur = self.db.execute(sql, a)
            self.db.commit()
            return cur

    def all(self, sql, *a):
        # Чтение строк — под блокировкой: соединение одно на все потоки стенда, и чужая запись между execute и fetch
        # сбрасывала курсор (под нагрузкой count(*) возвращал пустой результат).
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, a).fetchall()]

    def one(self, sql, *a):
        with self.lock:
            r = self.db.execute(sql, a).fetchone()
        return dict(r) if r else None

    def session(self, sid):
        r = self.one("select state from sessions where id=?", sid)
        return json.loads(r["state"]) if r else {}

    def save_session(self, sid, state):
        self.q("insert or replace into sessions values(?,?)", sid, json.dumps(state, ensure_ascii=False))

    def log(
        self,
        sid,
        user,
        question,
        decision,
        unit,
        citations,
        coverage,
        ms,
        ticket,
        mode,
        answer,
        shas=None,
        trace=None,
        flags=None,
    ):
        """Журнал — он же след аудита: вопрос, решение, пункты и их хеши на момент ответа, текст ответа и ход рассуждения."""
        return self.q(
            "insert into events(ts,session,user,question,decision,unit,citations,coverage,ms,ticket,mode,answer,shas,trace,"
            "flags) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            time.time(),
            sid,
            user,
            question,
            decision,
            unit,
            json.dumps(citations),
            coverage,
            ms,
            ticket,
            mode,
            answer,
            json.dumps(shas or {}),
            json.dumps(trace or [], ensure_ascii=False),
            json.dumps(flags or []),
        ).lastrowid

    def new_ticket_id(self):
        day = time.strftime("%y%m%d")
        n = self.one(
            "select coalesce(max(cast(substr(id, 10) as integer)), 0) n from tickets where id like ?", f"Q-{day}-%"
        )["n"]
        return f"Q-{day}-{n + 1:03d}"

    def notify(self, sid, text):
        self.q("insert into notices values(?,?,?)", sid, time.time(), text)

    def pop_notices(self, sid):
        with self.lock:  # прочитать и удалить одним шагом: уведомление, пришедшее между ними, не теряется
            rows = self.all("select rowid, text from notices where session=? order by ts", sid)
            for r in rows:
                self.q("delete from notices where rowid=?", r["rowid"])
        return [r["text"] for r in rows]

    def take_notices(self, prefix):
        """Уведомления для каналов, которые доставляют их сами (DION)."""
        with self.lock:
            rows = self.all("select rowid, session, text from notices where session like ? order by ts", prefix + "%")
            for r in rows:
                self.q("delete from notices where rowid=?", r["rowid"])
        return rows
