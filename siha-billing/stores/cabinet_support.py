"""Private support journal. Only the server chooses a customer's thread."""
from dataclasses import dataclass

from core import db
from core.cabinet import Message, Question, Reply
from stores import support_store as support


async def history(conn, thread, before: int | None = None):
    if not thread:
        return {"thread_id": None, "session": None, "messages": [], "before": None, "unread": 0}
    tid = thread["id"]
    session = await support.open_session_for_thread(conn, tid)
    rows = await conn.fetch(
        """SELECT m.id,m.direction,m.sender_role,m.text,m.file_type,m.file_name,m.file_size,m.created_at,
                  (p.attachment IS NOT NULL) AS downloadable
           FROM support_messages m LEFT JOIN imperia_support_payloads p ON p.message_id=m.id
           WHERE m.thread_id=$1 AND ($2::bigint IS NULL OR m.id<$2) ORDER BY m.id DESC LIMIT 51""",
        tid, before,
    )
    unread = await conn.fetchval(
        """SELECT count(*) FROM support_messages WHERE thread_id=$1 AND direction='out'
           AND ($2::timestamptz IS NULL OR created_at>$2)""", tid, thread["client_last_read_at"],
    )
    return {"thread_id": tid, "unread": unread, "topic": thread["title"],
            "session": {"id": session["id"], "status": session["status"]} if session else None,
            "messages": [dict(support.message_public(dict(row)), downloadable=row["downloadable"])
                         for row in reversed(rows[:50])],
            "before": rows[49]["id"] if len(rows) > 50 else None}


async def file_content(conn, message_id: int, *, user_id: int | None):
    return await conn.fetchval(
        """SELECT p.attachment FROM imperia_support_payloads p
           JOIN support_messages m ON m.id=p.message_id JOIN support_threads t ON t.id=m.thread_id
           WHERE m.id=$1 AND ($2::bigint IS NULL OR t.user_id=$2)""", message_id, user_id,
    )


async def _write(conn, tid: int, session, data: Message, channel: str, *, inbound: bool):
    raw = data.attachment.decode() if data.attachment else None
    name = data.attachment.name if raw else None
    direction = "in" if inbound else "out"
    previous = await conn.fetchrow(
        """SELECT m.id,m.direction,m.text,m.file_name,p.attachment,m.session_id
           FROM imperia_support_payloads p JOIN support_messages m ON m.id=p.message_id
           WHERE p.thread_id=$1 AND p.request_id=$2""", tid, data.request_id,
    )
    if previous:
        if (previous["direction"], previous["text"], previous["file_name"], previous["attachment"]) != (
                direction, data.text, name, raw):
            raise ValueError("Message ID conflict")
        return {"message_id": previous["id"], "session_id": previous["session_id"]}
    if not session:
        if not inbound:
            raise ValueError("Closed session")
        session = await support.create_session(conn, tid)
        await conn.execute("UPDATE support_sessions SET opened_at=now() WHERE id=$1", session["id"])
    sid = session["id"]
    row = await support.append_message(
        conn, thread_id=tid, session_id=sid, text=data.text, direction=direction, channel=channel,
        sender_role="client" if inbound else "owner", file_type="document" if raw else None,
        file_name=name, file_size=len(raw) if raw else None,
    )
    await conn.execute(
        """INSERT INTO imperia_support_payloads(message_id,thread_id,request_id,attachment)
           VALUES ($1,$2,$3,$4)""", row["id"], tid, data.request_id, raw,
    )
    await support.touch_thread(conn, tid)
    if inbound:
        await support.mark_client_msg(conn, sid)
        await conn.execute("UPDATE support_threads SET title=$2 WHERE id=$1", tid, data.topic)
    else:
        await support.mark_operator_reply(conn, sid)
    return {"message_id": row["id"], "session_id": sid}


@dataclass(frozen=True)
class Inbox:
    conn: object
    user_id: int
    telegram_id: int | None
    channel: str

    async def messages(self, before=None):
        thread = await support.find_open_thread_by_user(self.conn, self.user_id)
        return await history(self.conn, thread, before)

    async def send(self, data: Question):
        async with self.conn.transaction():
            await db.lock_user(self.conn, self.user_id)
            if await self.conn.fetchval("SELECT is_deleted FROM users WHERE user_id=$1", self.user_id):
                raise PermissionError
            thread = await support.find_open_thread_by_user(self.conn, self.user_id)
            if not thread:
                thread = await support.create_thread(
                    self.conn, tg_user_id=self.telegram_id, user_id=self.user_id, web_session=None,
                    person_kind="tg" if self.telegram_id else "web", forum_chat_id=0, title=data.topic,
                )
            tid = thread["id"]
            await self.conn.execute("SELECT FROM support_threads WHERE id=$1 FOR UPDATE", tid)
            session = await support.open_session_for_thread(self.conn, tid)
            return await _write(self.conn, tid, session, data, self.channel, inbound=True)

    async def mark_read(self):
        thread = await support.find_open_thread_by_user(self.conn, self.user_id)
        if thread:
            await support.stamp_client_read(self.conn, thread["id"])
        return {"status": "ok"}

    async def attachment(self, message_id):
        return await file_content(self.conn, message_id, user_id=self.user_id)


async def handle_session(conn, session_id: int, reply: Reply | None):
    async with conn.transaction():
        thread = await conn.fetchrow(
            """SELECT t.id FROM support_threads t JOIN support_sessions s ON s.thread_id=t.id
               WHERE s.id=$1 AND t.status='open' FOR UPDATE OF t""", session_id,
        )
        if not thread:
            raise ValueError("Unknown session")
        session = await support.open_session_for_thread(conn, thread["id"])
        if not session or session["id"] != session_id:
            raise ValueError("Session changed")
        if reply:
            return await _write(conn, thread["id"], session, reply, "web", inbound=False)
        await support.close_session(conn, session_id, "admin")
        return {"status": "closed"}
