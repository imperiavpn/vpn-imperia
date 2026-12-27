"""Versioned private account endpoints. Authenticated identity is never part of a business DTO."""
from hashlib import sha256
import secrets
import time
from typing import Annotated
from uuid import UUID

from asyncpg import UniqueViolationError
from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from pydantic import Field, SecretStr
from redis.exceptions import RedisError

from core import admin_access, auth, config, ratelimit, redis_store
from core.cabinet import Checkout, DeviceAction, Input, Invitation, Phone, Question, Renewal, Selection
from core.utils import real_ip
from stores import cabinet
from stores.admin_access import consume_launch


def error(status: int, code: str):
    return JSONResponse({"error": code}, status_code=status)


class LoginRequired(Exception):
    pass


# Public codes are stable. Do not send internal exception strings or user input back to clients.
CONFLICTS = {
    "Unknown promo": "promo_unavailable",
    "Invalid code": "promo_unavailable",
    "Inactive promo": "promo_unavailable",
    "No discount on this order": "promo_unavailable",
    "Promo limit reached": "promo_unavailable",
    "Trial only available to new subscribers on one device": "trial_unavailable",
    "Complete or cancel the pending order first": "pending_order",
    "Referral spending disabled for this draw": "credit_disabled",
    "Insufficient referral balance": "insufficient_credit",
    "Tier not offered by this tariff": "invalid_tier",
    "Tariff unavailable": "tariff_unavailable",
    "Subscription inactive": "subscription_inactive",
    "Invalid phone": "invalid_phone",
}


class PrivateRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def route(request: Request):
            try:
                response = await handler(request)
            except RequestValidationError:
                # Validation details can contain passwords, launch signatures or private messages.
                response = error(422, "invalid_request")
            except LoginRequired:
                response = error(401, "login_required")
            except PermissionError:
                response = error(403, "access_denied")
            except cabinet.OrderNotFound:
                response = error(404, "not_found")
            except ValueError as exc:
                response = error(409, CONFLICTS.get(str(exc), "conflict"))
            except UniqueViolationError:
                response = error(409, "conflict")
            except RedisError:
                response = error(503, "sessions_unavailable")
            response.headers["Cache-Control"] = "private, no-store"
            return response

        return route


router = APIRouter(prefix="/api/v1", route_class=PrivateRoute)


class Login(Input):
    email: str = Field(min_length=3, max_length=255)
    password: SecretStr = Field(min_length=1, max_length=72)


class Telegram(Input):
    initData: SecretStr = Field(min_length=1, max_length=16384)


async def issue_session(uid: int):
    # The opaque nonce can be invalidated without invalidating the user's other devices.
    nonce = "v1-" + secrets.token_hex(32)
    ttl = min(config.SESSION_TTL_DAYS * 86400, 86400)
    await redis_store.setex("entry:tg:" + nonce, str(uid), ttl)
    response = JSONResponse({"status": "ok"})
    response.set_cookie(config.SESSION_COOKIE_NAME, await auth.create_session_cookie(uid, nonce),
                        secure=True, httponly=True, samesite="lax", max_age=ttl, path="/")
    return response


@router.post("/auth/login")
async def login(data: Login, request: Request):
    email = data.email.strip().lower()
    for rule, subject in (("login_ip", real_ip(request)), ("login_email", sha256(email.encode()).hexdigest())):
        if not (await ratelimit.check(rule, subject)).allowed:
            return error(429, "try_later")
    password = data.password.get_secret_value()
    if len(password.encode()) > 72 or "\0" in email:
        return error(401, "invalid_login")
    row = await request.app.state.db.fetchrow(
        """SELECT user_id,password_hash FROM users WHERE email=$1 AND email_verified_at IS NOT NULL
           AND NOT is_frozen AND NOT is_deleted AND NOT is_chargeback_banned""", email,
    )
    if not row or not await auth.verify_password_async(password, row["password_hash"]):
        return error(401, "invalid_login")
    return await issue_session(row["user_id"])


@router.post("/auth/telegram")
async def telegram(data: Telegram, request: Request):
    try:
        bot_id = admin_access.admin_bot_id()
    except (OSError, ValueError):
        bot_id = None
    if not bot_id:
        return error(503, "telegram_not_configured")
    try:
        tg_id, digest = admin_access.verify_launch(data.initData.get_secret_value(), bot_id, int(time.time()))
    except (ValueError, RecursionError):
        return error(401, "invalid_launch")
    async with request.app.state.db.acquire() as conn, conn.transaction():
        if not await consume_launch(conn, digest):
            return error(401, "invalid_launch")
        uid = await cabinet.telegram_user(conn, tg_id)
        await cabinet.account(conn, uid)
    return await issue_session(uid)


@router.post("/auth/logout")
async def logout(request: Request):
    data = await auth.peek_session_data(request)
    if data and data.get("et", "").startswith("v1-"):
        await redis_store.delete("entry:tg:" + data["et"])
    response = JSONResponse({"status": "ok"})
    response.delete_cookie(config.SESSION_COOKIE_NAME, path="/")
    return response


async def current(request: Request):
    uid = await auth.read_session(request)
    if not uid:
        raise LoginRequired
    async with request.app.state.db.acquire() as conn:
        yield await cabinet.account(conn, uid)


Account = Annotated[cabinet.Cabinet, Depends(current)]
ItemID = Annotated[int, Path(gt=0, lt=2**63)]


@router.get("/tariffs")
async def tariffs(request: Request):
    async with request.app.state.db.acquire() as conn:
        return await cabinet.catalogue(conn)


@router.get("/profile")
async def profile(account: Account):
    return await account.profile()


@router.post("/orders/preview")
async def preview(data: Selection, account: Account):
    return await account.price(data)


@router.post("/orders")
async def create(data: Checkout, account: Account):
    return await account.price(data)


@router.get("/orders")
async def recent(account: Account):
    return await account.orders()


@router.get("/orders/{order_id}")
async def order(order_id: UUID, account: Account):
    return await account.order(order_id)


@router.post("/orders/{order_id}/cancel")
async def cancel(order_id: UUID, account: Account):
    return await account.cancel(order_id)


@router.post("/subscription/auto-renew")
async def auto_renew(data: Renewal, account: Account):
    return await account.renewal(data.enabled)


@router.post("/subscription/link")
async def link(account: Account):
    return await account.link()


@router.post("/subscription/link/reissue")
async def reissue(account: Account):
    return await account.link(renew=True)


@router.get("/devices")
async def devices(account: Account):
    return await account.devices()


@router.post("/devices")
async def manage(data: DeviceAction, account: Account):
    return await account.manage(data)


@router.get("/referrals")
async def referrals(account: Account):
    return await account.referrals()


@router.post("/referrals/bind")
async def bind(data: Invitation, account: Account):
    return await account.invite(data.invitation)


@router.get("/draw")
async def draw(account: Account):
    return await account.draw()


@router.post("/draw/phone")
async def phone(data: Phone, account: Account):
    return await account.phone(data.phone)


@router.get("/support")
async def inbox(account: Account, before: Annotated[int | None, Query(gt=0, lt=2**63)] = None):
    return await account.support.messages(before)


@router.post("/support")
async def send(data: Question, account: Account):
    return await account.support.send(data)


@router.post("/support/read")
async def read(account: Account):
    return await account.support.mark_read()


def download(raw):
    if not raw:
        return error(404, "not_found")
    return Response(content=raw, media_type="application/octet-stream",
                    headers={"Content-Disposition": "attachment", "X-Content-Type-Options": "nosniff"})


@router.get("/support/files/{message_id}")
async def file(message_id: ItemID, account: Account):
    return download(await account.support.attachment(message_id))
