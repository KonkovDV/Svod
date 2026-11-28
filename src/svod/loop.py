"""Служба качества в почте: обращения, обучение на ответах, жизненный цикл разъяснений.

Отдельного кабинета нет: заказчик работает в почте. Без SMTP/IMAP письма лежат файлами
в var/outbox и var/inbox — стенд работает без сети, а письмо не теряется при сбое SMTP.

Переписка по обращению — живая: служба качества подключает владельца процесса, сотрудник отвечает «всем»,
приходят автоответы. Агент сам решает, какое письмо — окончательный ответ (poll): автоответы и реплики
спросившего пропускает, «взяли в работу» и просьбу к коллеге считает промежуточными, первый содержательный
ответ службы качества или владельца процесса сохраняет как разъяснение. Ответ на письмо-подтверждение
исправляет или отзывает разъяснение.
"""

from __future__ import annotations

import email
import html
import imaplib
import json
import logging
import os
import re
import secrets
import smtplib
import threading
import time
from email import policy
from email.message import EmailMessage
from email.utils import formatdate, getaddresses, parseaddr

from . import VAR, verify

log = logging.getLogger(__name__)

RE_TICKET = re.compile(r"Q-\d{6}-\d{3,}")
GATE = threading.RLock()  # «нет ли уже такого обращения → создать» — одним шагом при параллельных сотрудниках
RE_QUOTED = re.compile(
    r"(?m)^(>.*|On .+ wrote:\s*|.{0,120}(написал|написала|пишет)(\(а\))?:\s*"
    r"|-{2,} ?(Original Message|Исходное сообщение).*|(От|From): .*)$"
)
RE_REF = re.compile(r"п\.\s?(\d{1,2}(?:\.\d{1,2}){1,3})")
RE_AUTO = re.compile(
    r"^\s*(автоответ|автоматический ответ|automatic reply|auto[- ]?reply|out of office|вне офиса|нет на месте"
    r"|undeliverable|не удалось доставить|delivery status)",
    re.I,
)
RE_INTERIM = re.compile(
    r"#в_работе|(взял\w*|приня\w+|бер[её]м|беру) в работу|вопрос в работе|разбираемся|выясня(ем|ю)"
    r"|уточн(им|ю|яем|яю)(?![а-яё]).{0,40}(верн\w+|ответ\w+|сообщ\w+)|верн(усь|[её]мся) с ответом|ответим (позже|до |в течение)"
    r"|нужно (время|уточнить)|(прошу|просьба|просим)\s+(вас\s+)?(ответить|подсказать|помочь|прокомментировать|подключиться"
    r"|дать ответ|посмотреть|уточнить)|подскажи(те)?,?\s+пожалуйста|(подключаю|добавляю|привлекаю|переадресую|пересылаю"
    r"|перенаправляю)",
    re.I,
)
RE_GREET = re.compile(
    r"^((коллеги|добрый день|доброе утро|добрый вечер|здравствуйте|привет)[^.!?\n]{0,30}"
    r"|[А-ЯЁ][а-яё]+(\s[А-ЯЁ][а-яё]+)?,(\s*(добрый день|здравствуйте|привет|доброе утро|добрый вечер))?)[\s,!.]*$",
    re.I,
)
RE_HEAD = re.compile(
    r"^((коллеги|добрый день|доброе утро|добрый вечер|здравствуйте|привет)[^.!?\n]{0,30}[.!]"
    r"|[А-ЯЁ][а-яё]+(\s[А-ЯЁ][а-яё]+)?,\s*(добрый день|здравствуйте|привет|доброе утро|добрый вечер)[.!,])\s+",
    re.I,
)
RE_ACK = re.compile(
    r"^(большое |огромное )?(спасибо|благодарю|пожалуйста|принято|ок|хорошо|отлично|понятно|верно|вс[её] верно"
    r"|да,? вс[её] верно|подтверждаю)(?![а-яё]).{0,40}$",
    re.I | re.S,
)
RE_MARK = re.compile(
    r"(?<![а-яё])(да|нет|можно|нельзя|нужно|запрещ\w*|разреш\w*|допуска\w*|необходим\w*|должен|должна|должны"
    r"|обязан\w*|требуется|вправе)(?![а-яё])|п\.\s?\d",
    re.I,
)
RE_SIGN = re.compile(r"(?mi)^\s*(--\s*$|с уважением|с наилучшими|best regards|kind regards|отправлено с |sent from )")
KIND = {
    "gap": "Вопрос без ответа в регламентах",
    "flag": "Сотрудник сообщил о несоответствии",
    "stale": "Разъяснение на перепроверку",
    "dispute": "Эксперты ответили по-разному",
    "proposal": "Предложение дополнить регламент",
}
NEEDS_REPLY = {"gap", "flag", "stale", "dispute"}
EDITS_NOTE = ("stale", "dispute")  # ответ на такое обращение правит уже сохранённое разъяснение
HEAD = {
    "gap": "Сотрудник {who} задал вопрос, на который агент не нашёл ответа в регламентах.",
    "flag": "Сотрудник {who} сообщил, что ответ агента не соответствует регламенту или практике.",
    "stale": "Изменился пункт регламента, к которому привязано разъяснение службы качества. "
    "Пока вы его не подтвердите, агент это разъяснение не использует.",
    "dispute": "На вопрос пришёл второй ответ ({who}), и он расходится с уже сохранённым разъяснением. "
    "Пока вы не выберете действующий ответ, агент это разъяснение не использует.",
    "proposal": "Этот вопрос задают часто, а ответа в регламенте нет: агент отвечает разъяснением службы качества.",
}
ASK_REPLY = (
    "\nОтветьте на это письмо — агент сохранит ответ как разъяснение службы качества и будет использовать его "
    "для похожих вопросов. Можно подключить к переписке владельца процесса: агент дождётся содержательного ответа, "
    "а «взяли в работу» и просьбы к коллегам за ответ не примет. Чтобы привязать ответ к пункту, укажите номер, "
    "например «п. 8.4». Если ответ касается всех подразделений, напишите «для всех подразделений». "
    "Чтобы ответ не сохранялся, добавьте #не_сохранять.\n"
)
FIX_REPLY = (
    "\nЕсли ответ нужно исправить — ответьте на это письмо полным текстом: он заменит разъяснение. "
    "Чтобы убрать разъяснение, ответьте «#отозвать».\n"
)


def _send(msg, name):
    """Отправить письмо и сохранить копию в var/outbox. SVOD_SMTP_SSL=1 — SMTPS, SVOD_SMTP_STARTTLS=1 — STARTTLS;
    вход — SVOD_SMTP_USER и SVOD_SMTP_PASS. Копия нужна для страницы почты стенда и аудита; при сбое сервера
    письмо не теряется — оно остаётся в var/outbox.
    """
    out = VAR / "outbox"
    out.mkdir(parents=True, exist_ok=True)
    (out / name).write_bytes(msg.as_bytes())
    host = os.environ.get("SVOD_SMTP_HOST")
    if not host:
        return "outbox"
    try:
        port = int(os.environ.get("SVOD_SMTP_PORT", "25"))
        cls = smtplib.SMTP_SSL if os.environ.get("SVOD_SMTP_SSL") else smtplib.SMTP
        with cls(host, port, timeout=15) as s:
            if os.environ.get("SVOD_SMTP_STARTTLS"):
                s.starttls()
            if os.environ.get("SVOD_SMTP_USER"):
                s.login(os.environ["SVOD_SMTP_USER"], os.environ.get("SVOD_SMTP_PASS", ""))
            s.send_message(msg)
        return "smtp"
    except (OSError, smtplib.SMTPException) as e:
        log.warning("SMTP %s недоступен (%s): письмо %s осталось в var/outbox", host, e, name)
        return "outbox"


def _mailpit(cfg):
    """Непрочитанные письма агенту из Mailpit (SVOD_MAILPIT_URL) — почтовая песочница, которую предложили организаторы.

    Mailpit принимает письма по SMTP и отдаёт их по REST API; IMAP у него нет. Прочитанные письма помечаются, чтобы
    не разбирать их второй раз.
    """
    import urllib.parse
    import urllib.request

    base = os.environ.get("SVOD_MAILPIT_URL", "").rstrip("/")
    if not base:
        return []
    out = []
    try:
        q = urllib.parse.urlencode({"query": f"to:{cfg['bot_email']} is:unread", "limit": 100})
        with urllib.request.urlopen(f"{base}/api/v1/search?{q}", timeout=15) as r:
            ids = [m["ID"] for m in json.loads(r.read()).get("messages") or []]
        for i in ids:
            with urllib.request.urlopen(f"{base}/api/v1/message/{urllib.parse.quote(i)}/raw", timeout=15) as r:
                out.append(email.message_from_bytes(r.read(), policy=policy.default))
        if ids:
            body = json.dumps({"IDs": ids, "Read": True}).encode()
            req = urllib.request.Request(
                f"{base}/api/v1/messages", body, {"Content-Type": "application/json"}, method="PUT"
            )
            urllib.request.urlopen(req, timeout=15).close()
    except (OSError, ValueError, KeyError) as e:
        log.warning("Mailpit %s недоступен (%s): читаю только var/inbox", base, e)
    return out


def _letter(cfg, to, cc, subject, body, msgid=None, reply_to=None, sender=None, refs=None, auto=True):
    m = EmailMessage()
    m["From"], m["To"] = sender or cfg["bot_email"], to
    if cc:
        m["Cc"] = cc
    m["Subject"], m["Date"] = subject, formatdate(localtime=True)
    if msgid:
        m["Message-ID"] = msgid
    if reply_to:
        m["In-Reply-To"], m["References"] = reply_to, refs or reply_to
    if auto and not sender:
        m["Auto-Submitted"] = "auto-generated"  # письма агента: автоответчики на них не отвечают (RFC 3834)
    m.set_content(body)
    return m


def _refs(ix, ids):
    return "; ".join(f"{ix.by_id[i]['doc_title']}, {ix.by_id[i]['ref']}" for i in ids if i in ix.by_id)


def ticket(
    db, cfg, ix, kind, sid, user, question, unit, reason, found, answer=None, note=None, extra="", who=None, copy=True
):
    """Письмо в службу качества и запись обращения. gap, flag, stale ждут ответа; proposal — к сведению."""
    near = _refs(ix, found)
    with GATE:  # номер и запись обращения — одним шагом: сервер обслуживает сотрудников параллельно
        tid = db.new_ticket_id()
        msgid = f"<{tid}.{secrets.token_hex(8)}@svod.local>"  # неугадываемый: ответ принимается только в этой переписке
        db.q(
            "insert into tickets(id,ts,kind,session,user,question,unit,reason,found,status,msgid,answered,note,askers) "
            "values(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            tid,
            time.time(),
            kind,
            sid,
            user,
            question,
            unit,
            reason,
            json.dumps(found),
            "open" if kind in NEEDS_REPLY else "sent",
            msgid,
            None,
            note,
            json.dumps([[sid, user]] if sid else []),
        )
    body = (
        f"Коллеги, добрый день!\n\n{HEAD[kind].format(who=who or user or '(адрес не указан)')}\n\n"
        f"Вопрос: {question}\nПодразделение: {unit or 'не указано'}\nПричина: {reason}\n"
        + (f"Ответ агента: {answer}\n" if answer else "")
        + (f"Связанные пункты: {near}\n" if near else "")
        + (f"\n{extra}\n" if extra else "")
        + (
            ASK_REPLY
            if kind in NEEDS_REPLY
            else "\nРешение об изменении регламента принимаете вы: агент регламенты не меняет.\n"
        )
    )
    cc = user if copy and kind in ("gap", "flag") and user and "@" in user else None
    # перевод строки в вопросе — не заголовок
    subject = re.sub(r"\s+", " ", f"[Свод {tid}] {KIND[kind]}: {question[:70]}")
    m = _letter(cfg, cfg["quality_email"], cc, subject, body, msgid)
    _send(m, f"{tid}.eml")
    return tid


def signature(question):
    from .search import tokens

    return " ".join(sorted(set(tokens(question))))


def find_open(db, question, unit):
    """Тот же вопрос уже ждёт ответа службы качества — новое письмо не нужно (KCS: связать с существующим обращением)."""
    sig = signature(question)
    # обращения демонстрационной истории (svod demo) не перехватывают настоящие вопросы: на стенде жюри иначе увидело бы
    # «вопрос уже передан» и не смогло бы пройти сценарий службы качества
    rows = db.all(
        "select * from tickets where kind='gap' and status='open' and coalesce(unit,'')=? "
        "and coalesce(session,'') not like 'demo-%'",
        unit or "",
    )
    for t in rows:
        if signature(t["question"]) == sig:
            return t
    return None


def add_asker(db, tid, sid, user):
    row = db.one("select askers from tickets where id=?", tid)
    askers = json.loads(row["askers"] or "[]")
    if [sid, user] not in askers:
        askers.append([sid, user])
        db.q("update tickets set askers=? where id=?", json.dumps(askers), tid)
    return len(askers)


def propose(db, cfg, ix, note):
    """Разъяснение используют часто — предложить службе качества внести его в регламент."""
    cl = [ix.by_id[i] for i in json.loads(note["clauses"] or "[]") if i in ix.by_id]
    where = (
        f"регламент «{cl[0]['doc_title']}», раздел {cl[0]['section']}. {cl[0]['section_title']}"
        if cl
        else "регламент по теме"
    )
    db.q("update notes set proposed=1 where id=?", note["id"])
    when = time.strftime("%d.%m.%Y", time.localtime(note["ts"]))
    return ticket(
        db,
        cfg,
        ix,
        "proposal",
        None,
        None,
        note["question"],
        note["unit"],
        f"разъяснение от {when} использовано {note['uses']} раз",
        [c["id"] for c in cl],
        extra=f"Предлагаю дополнить {where} текстом:\n«{note['answer']}»",
    )


def check_stale(db, cfg, ix):
    """Изменился пункт, к которому привязано разъяснение, — разъяснение уходит службе качества на перепроверку."""
    out, days = [], cfg.get("note_review_days")
    for n in db.all("select * from notes where status='active'"):
        changed = [
            cid
            for cid, sha in json.loads(n["shas"] or "{}").items()
            if cid not in ix.by_id or ix.by_id[cid]["sha"] != sha
        ]
        # давно не подтверждалось: знание без срока годности стареет молча
        old = bool(days) and time.time() - n["ts"] > days * 86400
        if changed or old:
            db.q("update notes set status='review' where id=?", n["id"])
            why = (
                "изменились пункты: " + ", ".join(changed)
                if changed
                else f"разъяснение не подтверждалось больше {days} дней"
            )
            out.append(
                ticket(
                    db,
                    cfg,
                    ix,
                    "stale",
                    None,
                    None,
                    n["question"],
                    n["unit"],
                    why,
                    [c for c in changed if c in ix.by_id],
                    note=n["id"],
                    extra=f"Текущее разъяснение: «{n['answer']}»\nОтветьте актуальным текстом; "
                    "если разъяснение по-прежнему верно, повторите его.",
                )
            )
    return out


def _fetch(cfg=None):
    msgs, host = _mailpit(cfg) if cfg else [], os.environ.get("SVOD_IMAP_HOST")
    if host:
        try:
            ssl = bool(os.environ.get("SVOD_IMAP_SSL"))
            im = (imaplib.IMAP4_SSL if ssl else imaplib.IMAP4)(
                host, int(os.environ.get("SVOD_IMAP_PORT", "993" if ssl else "143"))
            )
            im.login(os.environ.get("SVOD_IMAP_USER", ""), os.environ.get("SVOD_IMAP_PASS", ""))
            im.select("INBOX")
            for num in im.search(None, "UNSEEN")[1][0].split():
                msgs.append(email.message_from_bytes(im.fetch(num, "(RFC822)")[1][0][1], policy=policy.default))
            im.logout()
        except (OSError, imaplib.IMAP4.error) as e:
            log.warning("IMAP %s недоступен (%s): читаю только var/inbox", host, e)
    box = VAR / "inbox"
    (box / "done").mkdir(parents=True, exist_ok=True)
    for p in sorted(box.glob("*.eml")):
        msgs.append(email.message_from_bytes(p.read_bytes(), policy=policy.default))
        p.rename(box / "done" / p.name)
    return msgs


def _link(ix, text, unit, found):
    """Пункты, названные в ответе («п. 8.4»): сначала в документах связанных пунктов, потом в подразделении."""
    docs, out = {ix.by_id[i]["doc"] for i in found if i in ix.by_id}, []
    for no in RE_REF.findall(text):
        cand = [c for c in ix.clauses if c["no"] == no and (not docs or c["doc"] in docs)]
        if len(cand) != 1:
            cand = [c for c in ix.clauses if c["no"] == no and (not unit or c["unit"] == unit)]
        if len(cand) == 1:
            out.append(cand[0]["id"])
    return out


def clean(text):
    """Текст ответа без цитаты исходного письма, подписи и приветствия — дословно, без пересказа."""
    cut = RE_QUOTED.search(text)
    text = text[: cut.start()] if cut else text
    cut = RE_SIGN.search(text)
    text = (text[: cut.start()] if cut else text).strip()
    lines = text.split("\n")
    while lines and (not lines[0].strip() or RE_GREET.match(lines[0].strip())):
        lines.pop(0)
    return RE_HEAD.sub(
        "", "\n".join(lines).strip(), count=1
    ).strip()  # «Добрый день! Перенос…» — приветствие в той же строке


def interim(text):
    """Промежуточное письмо: «взяли в работу», просьба к коллеге ответить, встречный вопрос — содержательного ответа нет."""
    if "#в_работе" in text.lower():
        return True
    parts = [x.strip() for x in re.split(r"(?<=[.!?])\s+|\n+", text) if x.strip()]
    return not [
        x
        for x in parts
        if not x.endswith("?") and not RE_INTERIM.search(x) and not RE_GREET.match(x) and not RE_ACK.match(x)
    ]


def uncertain(question, text):
    """Короткое письмо без слов вопроса и без признаков ответа («да», «нельзя», «п. 8.4») — возможно, промежуточное.

    Такое письмо агент не выбрасывает и не принимает молча: сохраняет «в карантин» и просит службу качества подтвердить.
    """
    from .search import tokens

    q, t = set(tokens(question)), set(tokens(text))
    related = any(a[:5] == b[:5] for a in q for b in t)  # «перенести» и «перенос» — одно и то же
    return len(text.split()) < 12 and not related and not RE_MARK.search(text)


def _auth_fail(m, cfg):
    """Вердикт почтового шлюза о подлинности отправителя (Authentication-Results, RFC 8601).

    Сами подпись не проверяем — это дело шлюза. Письмо с проваленной проверкой не принимаем; при require_auth
    не принимаем и письмо без подтверждения. auth_serv_id — имя своего шлюза: чужой заголовок не считается.
    """
    serv = (cfg.get("auth_serv_id") or "").lower()
    heads = [str(v).lower() for v in (m.get_all("Authentication-Results") or [])]
    # RFC 8601: authserv-id — первое поле; заголовок с чужим authserv-id мог добавить сам отправитель
    res = " ".join(h for h in heads if not serv or h.split(";", 1)[0].strip() == serv)
    if re.search(r"(?<![a-z])(dkim|spf|dmarc)=(fail|softfail|permerror)", res):
        return "почтовый шлюз не подтвердил отправителя (DKIM, SPF или DMARC)"
    if cfg.get("require_auth") and not re.search(r"(?<![a-z])(dkim|dmarc)=pass", res):
        return "нет подтверждения отправителя от почтового шлюза"
    return None


def _auto(m):
    """Автоответ («в отпуске»), рассылка или отчёт о доставке — не ответ службы качества."""
    if str(m.get("Auto-Submitted", "no")).lower() not in ("no", "") or m.get("X-Autoreply") or m.get("X-Autorespond"):
        return True
    return str(m.get("Precedence", "")).lower() in ("bulk", "junk", "auto_reply", "list") or bool(
        RE_AUTO.match(str(m.get("Subject", "")))
    )


def conflict_note(clash):
    """Предупреждение о расхождении разъяснения с пунктом регламента: для сотрудника и для письма службе качества."""
    if not clash:
        return ""
    where = "; ".join(f"{c['doc_title']}, {c['ref']}: {why}" for c, why in clash)
    return (
        f"Внимание: разъяснение расходится с регламентом ({where}). Пока регламент не изменён, действует его текст; "
        "отступить от него можно только по решению руководителя с соответствующими полномочиями."
    )


def _receipt(db, cfg, ix, row, m, sender, text, unit, linked, what, emails, confirm=False, clash=()):
    """Письмо-подтверждение: что именно сохранено и как это исправить. Ответ на него правит разъяснение.

    confirm — агент не уверен, что письмо было окончательным ответом: разъяснение в карантине, просим подтвердить.
    clash — ответ расходится с пунктом регламента: служба качества решает, исправить ответ или изменить регламент.
    """
    rid = f"<{row['id']}.r{secrets.token_hex(6)}@svod.local>"
    near = _refs(ix, linked)
    src = str(m.get("Message-ID") or row["msgid"])
    lead = (
        (
            f"Не уверен, что это окончательный ответ на вопрос сотрудника, поэтому пока его не использую:\n\n«{text}»\n\n"
            "Если это и есть ответ — ответьте на это письмо словом «подтверждаю». Если нет — просто продолжайте переписку: "
            "я дождусь содержательного ответа.\n\n"
        )
        if confirm
        else f"Спасибо! {what.capitalize()}, агент будет использовать его для похожих вопросов.\n\n«{text}»\n\n"
    )
    if clash and not confirm:
        lead += (
            conflict_note(clash)
            + " Сотрудники увидят ответ с этим предупреждением. Если ответ неточен — ответьте на это письмо исправленным "
            "текстом; если устарел регламент — передайте его владельцу процесса на изменение.\n\n"
        )
    r = _letter(
        cfg,
        sender,
        None if confirm else emails or None,
        f"Re: [Свод {row['id']}] {what}",
        lead
        + f"Вопрос: {row['question']}\nПодразделение: {unit or 'все'}\n"
        + (f"Привязано к пунктам: {near}\n" if near else "")
        + ("" if confirm else FIX_REPLY),
        rid,
        src,
        refs=f"{row['msgid']} {src}",
    )
    _send(r, f"{row['id']}-receipt.eml")
    db.q("update tickets set receipt=trim(coalesce(receipt,'') || ' ' || ?) where id=?", rid, row["id"])


class _Verdicts(list):
    """Вердикты агента по письмам: список для вызывающего кода и запись в журнал почты (страница /mail стенда)."""

    def __init__(self, db):
        super().__init__()
        self.db, self.msgid = db, ""

    def append(self, item):
        super().append(item)
        if self.msgid:
            self.db.q("insert or replace into mail_log values(?,?,?,?)", self.msgid, item[0], item[1], time.time())


def poll(db, cfg, ix):
    """Письма переписки -> разъяснения в базе знаний. Вернуть [(обращение, что сделано)]."""
    allowed, done = {s.lower() for s in cfg["quality_senders"]}, _Verdicts(db)
    for m in _fetch(cfg):
        done.msgid = str(m.get("Message-ID") or "")
        thread = " ".join(str(m.get(h, "")) for h in ("In-Reply-To", "References"))
        t = RE_TICKET.search(thread + " " + str(m.get("Subject", "")))
        row = db.one("select * from tickets where id=?", t.group(0)) if t else None
        if not row or row["status"] not in ("open", "answered"):
            continue
        to_receipt = any(r in thread for r in (row.get("receipt") or "").split())
        # номер в теме можно подделать, Message-ID нашего письма — нет
        if row["msgid"] not in thread and not to_receipt:
            done.append((row["id"], "пропущено: письмо не из переписки по обращению"))
            continue
        if _auto(m):
            done.append((row["id"], "пропущено: автоответ"))
            continue
        bad = _auth_fail(m, cfg)
        if bad:
            done.append((row["id"], f"пропущено: {bad}"))
            continue
        sender = parseaddr(str(m.get("From", "")))[1].lower()
        rcpt = " ".join(str(m.get(h, "")) for h in ("To", "Cc")).lower()
        askers = json.loads(row.get("askers") or "[]") or [[row["session"], row["user"]]]
        asked = {(u or "").lower() for _, u in askers}
        if sender not in allowed and sender in asked:
            done.append((row["id"], "пропущено: письмо спросившего — не ответ службы качества"))
            continue
        experts = set(json.loads(row.get("experts") or "[]"))
        if sender in allowed:  # кого служба качества поставила в получатели, того она и подключила к ответу
            own = allowed | asked | {cfg["bot_email"].lower(), cfg["quality_email"].lower()}
            invited = {a.lower() for _, a in getaddresses([str(m.get(h, "")) for h in ("To", "Cc")]) if a} - own
            if invited - experts:
                experts |= invited
                db.q("update tickets set experts=? where id=?", json.dumps(sorted(experts)), row["id"])
        # Пополняет базу служба качества или владелец процесса: тот, кого она подключила к этой переписке, либо владелец
        # из реестра (process_owners). Служба качества обязана быть в копии — так она видит каждый принятый ответ.
        domains = {d.lower() for d in cfg.get("trusted_domains", [])}
        owner = (
            (sender in experts or sender in {o.lower() for o in cfg.get("process_owners", [])})
            and (not domains or sender.split("@")[-1] in domains)
            and cfg["quality_email"].lower() in rcpt
        )
        if sender not in allowed and not owner:
            done.append(
                (
                    row["id"],
                    f"пропущено: {sender} не из службы качества и не подключён ею к переписке "
                    "(или служба качества не в копии)",
                )
            )
            continue
        part = m.get_body(preferencelist=("plain", "html"))
        raw = part.get_content() if part else ""
        if part is not None and part.get_content_type() == "text/html":
            raw = html.unescape(re.sub(r"<[^>]+>", "", re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>", "\n", raw)))
        text = clean(raw)
        if not text:
            done.append((row["id"], "пропущено: в письме нет текста ответа"))
            continue
        now, low = time.time(), text.lower()  # в цитате письма агента «#не_сохранять» и «#отозвать» есть всегда
        emails = ", ".join(dict.fromkeys(u for _, u in askers if u and "@" in u))
        if row["status"] == "answered":  # разъяснение уже сохранено: его правит только ответ на письмо-подтверждение
            note = (
                db.one("select * from notes where id=?", row["note"])
                if row["kind"] in EDITS_NOTE and row["note"]
                else db.one("select * from notes where ticket=? order by id desc", row["id"])
            )
            if not to_receipt or not note:
                tid = _dispute(db, cfg, ix, row, note, sender, text) if note and not to_receipt else None
                done.append(
                    (row["id"], f"второй ответ расходится с сохранённым: разъяснение на перепроверке, обращение {tid}")
                    if tid
                    else (
                        row["id"],
                        "пропущено: ответ уже сохранён; чтобы исправить его, ответьте на письмо-подтверждение",
                    )
                )
            elif "#отозвать" in low or "#не_сохранять" in low:
                db.q("update notes set status='withdrawn' where id=?", note["id"])
                for s_id, _ in askers:
                    if s_id:
                        db.notify(
                            s_id,
                            f"Служба качества отозвала разъяснение по вопросу «{row['question']}». Я больше его не использую.",
                        )
                done.append((row["id"], "разъяснение отозвано"))
            elif RE_ACK.match(text) or interim(text):
                done.append((row["id"], "пропущено: подтверждение, разъяснение не изменено"))
            else:
                unit = None if re.search(r"для всех подразделений|#для_всех", text, re.I) else note["unit"]
                named = _link(ix, text, unit, json.loads(note["clauses"] or "[]"))
                linked = named or json.loads(note["clauses"] or "[]")
                body = re.sub(r"\s*#для_всех", "", text).strip()
                db.q(
                    "update notes set answer=?, unit=?, clauses=?, shas=?, author=?, ts=?, status='active', link=? where id=?",
                    body,
                    unit,
                    json.dumps(linked),
                    json.dumps({i: ix.by_id[i]["sha"] for i in linked if i in ix.by_id}),
                    sender,
                    now,
                    "explicit" if named else (note.get("link") or "auto"),
                    note["id"],
                )
                for s_id, _ in askers:
                    if s_id:
                        db.notify(s_id, f"Служба качества уточнила ответ на ваш вопрос «{row['question']}»:\n{body}")
                _receipt(db, cfg, ix, row, m, sender, body, unit, linked, "разъяснение исправлено", emails)
                done.append((row["id"], "разъяснение исправлено"))
            continue
        if "#не_сохранять" in low:
            db.q("update tickets set status='closed', answered=? where id=?", now, row["id"])
            done.append((row["id"], "закрыто без сохранения"))
            continue
        held = (
            db.one("select * from notes where id=? and status='pending'", row["pending"])
            if row.get("pending")
            else None
        )
        if held and to_receipt and RE_ACK.match(text):  # служба качества подтвердила ответ из карантина
            db.q("update notes set status='active', ts=? where id=?", now, held["id"])
            db.q("update tickets set status='answered', answered=?, pending=null where id=?", now, row["id"])
            for s_id, _ in askers:
                if s_id:
                    db.notify(s_id, f"Служба качества ответила на ваш вопрос «{row['question']}»:\n{held['answer']}")
            done.append((row["id"], "подтверждено: разъяснение действует"))
            continue
        if interim(text):  # «взяли в работу», «Иван, подскажи»: ждём содержательного ответа, обращение открыто
            ask = [x.strip() for x in re.split(r"(?<=[.!?])\s+|\n+", text) if x.strip().endswith("?")]
            for s_id, _ in askers:
                if not s_id:
                    continue
                if ask and (sender in allowed or owner):  # встречный вопрос эксперта: без ответа сотрудника дело стоит
                    db.notify(
                        s_id,
                        f"Служба качества уточняет по вашему вопросу «{row['question']}»: «{ask[-1]}» "
                        "Ответьте в переписке — вы в копии письма.",
                    )
                elif not row.get("interim"):
                    db.notify(
                        s_id, f"Служба качества взяла ваш вопрос «{row['question']}» в работу. Ответ придёт сюда."
                    )
            db.q("update tickets set interim=coalesce(interim,0)+1 where id=?", row["id"])
            done.append((row["id"], "промежуточный ответ: жду окончательного, обращение открыто"))
            continue
        unit = None if re.search(r"для всех подразделений|#для_всех", text, re.I) else row["unit"]
        found = json.loads(row["found"] or "[]")
        named = _link(ix, text, unit, found)
        linked = named or found
        shas = {i: ix.by_id[i]["sha"] for i in linked if i in ix.by_id}
        body = re.sub(r"\s*#(для_всех|ответ)", "", text).strip()
        if held:  # пришёл содержательный ответ — письмо из карантина больше не нужно
            db.q("delete from notes where id=?", held["id"])
            db.q("update tickets set pending=null where id=?", row["id"])
        # «#ответ» — служба качества сама говорит, что это ответ: короткое «Да.» принимается без карантина
        if row["kind"] not in EDITS_NOTE and "#ответ" not in low and uncertain(row["question"], body):
            # Не похоже ни на «взяли в работу», ни на ответ: в базу знаний молча не берём и не теряем — карантин.
            nid = db.q(
                "insert into notes(ts,question,answer,unit,clauses,shas,author,ticket,link,status) values(?,?,?,?,?,?,?,?,?,?)",
                now,
                row["question"],
                body,
                unit,
                json.dumps(linked),
                json.dumps(shas),
                sender,
                row["id"],
                "explicit" if named else "auto",
                "pending",
            ).lastrowid
            db.q("update tickets set pending=? where id=?", nid, row["id"])
            _receipt(
                db, cfg, ix, row, m, sender, body, unit, linked, "нужно подтверждение ответа", emails, confirm=True
            )
            done.append((row["id"], "не уверен, что ответ окончательный: в карантине, жду подтверждения"))
            continue
        if row["kind"] in EDITS_NOTE and row["note"]:
            db.q(
                "update notes set answer=?, unit=?, clauses=?, shas=?, author=?, ts=?, status='active', proposed=0, link=? where id=?",
                body,
                unit,
                json.dumps(linked),
                json.dumps(shas),
                sender,
                now,
                "explicit" if named else "auto",
                row["note"],
            )
            what = "разъяснение обновлено"
        else:
            db.q(
                "insert into notes(ts,question,answer,unit,clauses,shas,author,ticket,link) values(?,?,?,?,?,?,?,?,?)",
                now,
                row["question"],
                body,
                unit,
                json.dumps(linked),
                json.dumps(shas),
                sender,
                row["id"],
                "explicit" if named else "auto",
            )
            what = "сохранено как разъяснение"
        # Ответ службы качества дополняет регламент и не отменяет его: расхождение с пунктом, который назван в ответе,
        # видят и сотрудник, и служба качества (заказчик, встреча 27.11)
        clash = verify.contradicts(body, [ix.by_id[i] for i in named if i in ix.by_id])
        warn = conflict_note(clash)
        db.q("update tickets set status='answered', answered=? where id=?", now, row["id"])
        for s_id, _ in askers:  # ответ получают все, кто задал этот вопрос
            if s_id:
                db.notify(
                    s_id,
                    f"Служба качества ответила на ваш вопрос «{row['question']}»:\n{body}"
                    + (f"\n\n{warn}" if warn else ""),
                )
        _receipt(db, cfg, ix, row, m, sender, body, unit, linked, what, emails, clash=clash)
        done.append((row["id"], what))
    return done


def _dispute(db, cfg, ix, row, note, sender, text):
    """Второй эксперт ответил на уже сохранённое обращение — и иначе. Номер нового обращения или None.

    Расхождение ищет код, как у разъяснения с пунктом: запрет против разрешения или другой срок в той же единице.
    Тогда разъяснение уходит на перепроверку (агент его не использует), а служба качества получает письмо с обоими
    ответами; её ответ на это письмо становится действующим разъяснением. Ответ того же автора, подтверждение и
    промежуточное письмо расхождением не считаются: они по-прежнему пропускаются.
    """
    if note["status"] != "active" or sender == (note.get("author") or "").lower():
        return None
    if RE_ACK.match(text) or interim(text) or not verify.contradicts(text, [{"text": note["answer"]}]):
        return None
    why = verify.contradicts(text, [{"text": note["answer"]}])[0][1]
    why = why.replace("в пункте", "в сохранённом ответе").replace("в ответе", "во втором ответе")
    db.q("update notes set status='review' where id=?", note["id"])
    return ticket(
        db,
        cfg,
        ix,
        "dispute",
        None,
        None,
        row["question"],
        note["unit"],
        f"ответы расходятся: {why}",
        json.loads(note["clauses"] or "[]"),
        note=note["id"],
        extra=f"Сохранённый ответ ({note['author']}): «{note['answer']}»\nВторой ответ ({sender}): «{clean(text)}»\n"
        "Ответьте на это письмо действующим текстом: агент сохранит его вместо обоих.",
        who=sender,
    )


def recall(db, cfg, ix, days=180):
    """Отзыв устаревших ответов: изменился пункт, по которому агент уже ответил, — сообщить тем, кто получил ответ.

    В журнале у каждого ответа лежат хеши процитированных пунктов. После новой выгрузки регламентов сравниваем их
    с текущими: сотрудник получает уведомление в чат и письмо с действующей редакцией пункта.
    """
    out, seen = [], set()
    for e in db.all(
        "select * from events where coalesce(recalled,0)=0 and shas is not null and shas not in ('', '{}') and ts>? "
        "order by ts desc",
        time.time() - days * 86400,
    ):
        changed = [c for c, sha in json.loads(e["shas"]).items() if c not in ix.by_id or ix.by_id[c]["sha"] != sha]
        if not changed:
            continue
        db.q("update events set recalled=1 where id=?", e["id"])
        key = (e["session"], e["user"], tuple(sorted(changed)))
        if key in seen:
            continue
        seen.add(key)
        new = "\n".join(
            f"{ix.by_id[c]['doc_title']}, {ix.by_id[c]['ref']}: «{ix.by_id[c]['text'][:600]}»"
            if c in ix.by_id
            else f"{c}: пункт исключён из регламента"
            for c in changed
        )
        when = time.strftime("%d.%m.%Y", time.localtime(e["ts"]))
        text = (
            f"Регламент изменился. {when} вы спрашивали: «{e['question']}». Пункт, по которому я тогда ответил, с тех пор "
            f"изменён. Действующая редакция:\n{new}\n\nЕсли нужен ответ по новой редакции — задайте вопрос ещё раз."
        )
        if e["session"]:
            db.notify(e["session"], text)
        if e["user"] and "@" in e["user"]:
            _send(
                _letter(cfg, e["user"], None, "[Свод] Изменился пункт регламента, по которому вы получали ответ", text),
                f"recall-{e['id']}.eml",
            )
        out.append(e["id"])
    return out


def purge(db, cfg, days=None):
    """Срок хранения журнала (settings: retention_days; 0 — хранить всё). Возвращает, сколько записей затронуто.

    Удаляются реплики журнала старше срока вместе с оценками к ним; в обращениях старше срока стираются адрес и
    сессия сотрудника. Разъяснения службы качества и тексты обращений остаются: это база знаний, а не данные
    сотрудника. Так журнал не копит вопросы и адреса дольше, чем нужно для аналитики.
    """
    days = cfg.get("retention_days", 0) if days is None else days
    if not days or days <= 0:
        return {"events": 0, "tickets": 0}
    edge = time.time() - days * 86400
    old = [r["id"] for r in db.all("select id from events where ts<?", edge)]
    for table in ("feedback", "reviews"):
        db.q(f"delete from {table} where event in (select id from events where ts<?)", edge)  # noqa: S608 — имя из кода
    db.q("delete from events where ts<?", edge)
    db.q("delete from notices where ts<?", edge)
    db.q("update hints set user='' where ts<?", edge)
    n = db.q(
        "update tickets set user='', session='', askers='[]' where ts<? and (user!='' or session!='')", edge
    ).rowcount
    return {"events": len(old), "tickets": n}


def overdue(db, cfg):
    """Обращения, на которые служба качества не ответила в срок (quality_sla_hours): [{id, question, hours}]."""
    limit = cfg.get("quality_sla_hours", 48) * 3600
    now = time.time()
    return [
        {"id": t["id"], "question": t["question"], "hours": int((now - t["ts"]) / 3600), "reminded": t.get("reminded")}
        for t in db.all("select * from tickets where status='open' and kind in ('gap','flag') order by ts")
        if now - t["ts"] > limit
    ]


def remind(db, cfg, ix):
    """Одно напоминание службе качества о вопросе без ответа: сотрудник не должен остаться без ничего."""
    out = []
    for t in overdue(db, cfg):
        if t["reminded"]:
            continue
        row = db.one("select * from tickets where id=?", t["id"])
        m = _letter(
            cfg,
            cfg["quality_email"],
            None,
            f"Re: [Свод {t['id']}] Напоминание: вопрос ждёт ответа {t['hours']} ч",
            f"Коллеги, добрый день!\n\nВопрос сотрудника ждёт ответа {t['hours']} ч:\n«{t['question']}»\n" + ASK_REPLY,
            f"<{t['id']}.n{secrets.token_hex(4)}@svod.local>",
            row["msgid"],
        )
        _send(m, f"{t['id']}-reminder.eml")
        db.q("update tickets set reminded=? where id=?", time.time(), t["id"])
        out.append(t["id"])
    return out


def make_reply(db, cfg, tid, text, sender=None, cc=None, receipt=False, headers=None):
    """Положить в var/inbox письмо переписки — для стенда без почтового сервера. receipt — ответ на письмо-подтверждение."""
    row = db.one("select * from tickets where id=?", tid)
    ref = ((row.get("receipt") or "").split()[-1:] or [None])[0] if row and receipt else row["msgid"] if row else None
    m = _letter(
        cfg,
        cfg["bot_email"],
        cc,
        f"Re: [Свод {tid}]",
        text,
        f"<{tid}-r{secrets.token_hex(4)}@quality.local>",
        ref or f"<{tid}@svod.local>",
        sender or cfg["quality_senders"][0],
    )
    for k, v in (headers or {}).items():
        m[k] = v
    box = VAR / "inbox"
    box.mkdir(parents=True, exist_ok=True)
    (box / f"{tid}-{time.time_ns()}.eml").write_bytes(m.as_bytes())


def digest(db, cfg, ix):
    """Сводка для службы качества письмом: пробелы, практика, предложения, нормоконтроль."""
    from .report import lint, stats

    s, lt = stats(db, ix), lint(ix, cfg.get("lint_ignore", []))
    d = s["decisions"]
    lines = [
        f"Вопросов: {s['total']}. По регламентам: {d.get('answer', 0) + d.get('compare', 0)}, "
        f"уточнений: {d.get('clarify', 0)}, практика: {d.get('practice', 0)}, в службу качества: {d.get('escalated', 0)}, "
        f"вне базы: {d.get('out_of_scope', 0)}. Медиана ответа: {s['median_ms']} мс.",
        "",
        "Ждут ответа:",
    ]
    lines += [f"  {g['id']} [{KIND.get(g['kind'], g['kind'])}] {g['question']}" for g in s["gaps"][:10]] or ["  нет"]
    late = overdue(db, cfg)
    if late:
        lines += ["", f"Без ответа дольше {cfg.get('quality_sla_hours', 48)} ч:"]
        lines += [f"  {t['id']} ({t['hours']} ч) {t['question']}" for t in late[:10]]
    lines += ["", "Разъяснения (использований):"]
    lines += [
        f"  №{n['id']} ({n['uses']}) {n['question']}" + (" — на перепроверке" if n["status"] == "review" else "")
        for n in s["notes"][:10]
    ] or ["  нет"]
    lines += ["", "Нормоконтроль:"] + [f"  {b['where']}: ссылка {b['ref']} — {b['problem']}" for b in lt["broken_refs"]]
    lines += [f"  Сокращения без расшифровки: {', '.join(a for a, _ in lt['undefined_abbr'][:12])}"]
    body = "\n".join(lines)
    _send(
        _letter(
            cfg, cfg["quality_email"], None, f"[Свод] Сводка для службы качества на {time.strftime('%d.%m.%Y')}", body
        ),
        f"digest-{int(time.time())}.eml",
    )
    return body


def mailbox(db):
    """Письма для страницы-имитации почты: исходящие агента и ответы службы качества, новые сверху."""
    files = list((VAR / "outbox").glob("*.eml")) + list((VAR / "inbox" / "done").glob("*.eml"))
    out = []
    for p in sorted(files, key=lambda p: p.stat().st_mtime, reverse=True):
        m = email.message_from_bytes(p.read_bytes(), policy=policy.default)
        body = m.get_body(preferencelist=("plain",))
        t = RE_TICKET.search(str(m.get("Subject", "")))
        row = db.one("select status, kind from tickets where id=?", t.group(0)) if t else None
        out.append(
            {
                "from": str(m["From"]),
                "to": str(m["To"]),
                "cc": str(m.get("Cc") or ""),
                "subject": str(m["Subject"]),
                "date": str(m["Date"]),
                "body": body.get_content() if body else "",
                "ticket": t.group(0) if t else None,
                "verdict": (
                    db.one("select verdict from mail_log where msgid=?", str(m.get("Message-ID") or "")) or {}
                ).get("verdict"),
                "status": row and row["status"],
                "kind": row and row["kind"],
                "incoming": "inbox" in p.parts,
                "receipt": p.name.endswith("-receipt.eml"),
                "recall": p.name.startswith("recall-"),
            }
        )
    return out
