"""Versioned admin-only inspection and support. Mounted exclusively in admin_app."""
from typing import Annotated

from fastapi import APIRouter, Query, Request

from api.customer import PrivateRoute, download, error
from core.cabinet import Close, Reply
from stores import cabinet, cabinet_support, support_store

router = APIRouter(prefix="/admin/api/v1", route_class=PrivateRoute)
Record = Annotated[int, Query(gt=0, lt=2**63)]


@router.get("/summary")
async def summary(request: Request):
    counts = await request.app.state.db.fetchrow(
        """SELECT (SELECT count(*) FROM users WHERE NOT is_deleted) AS accounts,
                  (SELECT count(*) FROM subscription_periods WHERE starts_at<=now() AND ends_at>now()) AS active,
                  (SELECT count(*) FROM support_sessions WHERE status IN ('assigned','unassigned')) AS open_cases"""
    )
    return {"role": request.state.admin.role, **counts}


@router.get("/account")
async def account(request: Request, user_id: Record):
    async with request.app.state.db.acquire() as conn:
        customer = await cabinet.account(conn, await conn.fetchval("SELECT imperia_account($1)", user_id))
        return {"profile": await customer.profile(), "orders": (await customer.orders())["items"]}


@router.get("/support")
async def pending(request: Request, before: Annotated[int | None, Query(gt=0, lt=2**63)] = None):
    records = await request.app.state.db.fetch(
        """SELECT s.id AS session_id, t.id AS thread_id, t.user_id::text, t.title AS topic,
                  t.last_msg_at, s.status FROM support_sessions s JOIN support_threads t ON t.id=s.thread_id
           WHERE s.status IN ('unassigned','assigned') AND t.status='open'
             AND ($1::bigint IS NULL OR s.id<$1) ORDER BY s.id DESC LIMIT 100""", before,
    )
    return {"items": [dict(row) for row in records]}


@router.get("/support/history")
async def history(request: Request, thread_id: Record,
                  before: Annotated[int | None, Query(gt=0, lt=2**63)] = None):
    async with request.app.state.db.acquire() as conn:
        thread = await support_store.thread_by_id(conn, thread_id)
        if not thread:
            return error(404, "not_found")
        return await cabinet_support.history(conn, thread, before)


@router.get("/support/file")
async def attachment(request: Request, message_id: Record):
    raw = await cabinet_support.file_content(request.app.state.db, message_id, user_id=None)
    return download(raw)


@router.post("/support/reply")
async def reply(request: Request, data: Reply):
    async with request.app.state.db.acquire() as conn:
        return await cabinet_support.handle_session(conn, data.session_id, data)


@router.post("/support/close")
async def close(request: Request, data: Close):
    async with request.app.state.db.acquire() as conn:
        return await cabinet_support.handle_session(conn, data.session_id, None)
