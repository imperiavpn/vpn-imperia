"""Versioned private account endpoints. Authenticated identity is never part of a business DTO."""
from hashlib import sha256
import time
from typing import Annotated, Literal
from uuid import UUID

from asyncpg import UniqueViolationError
from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from pydantic import Field, SecretStr
from redis.exceptions import RedisError

from core import admin_access, auth, config, identity, mail, ratelimit
from core.cabinet import Checkout, DeviceAction, Input, Invitation, Phone, Question, Renewal, Selection
from core.utils import real_ip
from stores import cabinet, identity as accounts
from stores.admin_access import consume_launch


def error(status: int, code: str):
    return JSONResponse({"error": code}, status_code=status)


class LoginRequired(Exception):
    pass


# Public codes are stable. Do not send internal exception strings or user input back to clients.
CONFLICTS = {
    "Invalid address": "invalid_address",
    "Invalid credentials": "invalid_credentials",
    "Choose subscription": "choose_subscription",
    "Already linked": "already_linked",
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
    "Cannot bind referrer": "invite_unavailable",
    "Self-referral": "invite_unavailable",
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


class EmailRequest(Input):
    email: str = Field(min_length=3, max_length=255)
    intent: Literal["register", "link"]


class EmailConfirmation(Login):
    challenge: str = Field(pattern=r"^[a-f0-9]{32}$")
    code: SecretStr = Field(min_length=8, max_length=8)


class SiteCode(Input):
    code: SecretStr = Field(min_length=22, max_length=22)


class LinkTelegram(SiteCode):
    password: SecretStr = Field(min_length=1, max_length=72)


class Telegram(Input):
    initData: SecretStr = Field(min_length=1, max_length=16384)


class CodeRequest(Telegram):
    intent: Literal["login", "link"]


async def limited(request: Request, email: str = "", *, sending=False) -> bool:
    ip_rule, email_rule = ("register_ip", "mail_address") if sending else ("login_ip", "login_email")
    if not (await ratelimit.check(ip_rule, real_ip(request))).allowed:
        return True
    return bool(email) and not (await ratelimit.check(email_rule, sha256(email.encode()).hexdigest())).allowed


async def issue_session(uid: int):
    response = JSONResponse({"status": "ok"})
    response.set_cookie(config.SESSION_COOKIE_NAME, await auth.create_session_cookie(uid),
                        secure=True, httponly=True, samesite="lax", max_age=auth.session_ttl(), path="/")
    return response


@router.post("/auth/login")
async def login(data: Login, request: Request):
    email = data.email.strip().lower()
    if await limited(request, email):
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


async def launch(data: Telegram, request: Request):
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
    return uid


@router.post("/auth/telegram")
async def telegram(data: Telegram, request: Request):
    uid = await launch(data, request)
    return uid if isinstance(uid, Response) else await issue_session(uid)


@router.post("/auth/telegram/code")
async def telegram_code(data: CodeRequest, request: Request):
    if await limited(request):
        return error(429, "try_later")
    uid = await launch(data, request)
    if isinstance(uid, Response):
        return uid
    return {"code": await identity.site_code(uid, data.intent), "expires_in": identity.TELEGRAM_TTL}


@router.post("/auth/telegram/redeem")
async def telegram_login(data: SiteCode, request: Request):
    if await limited(request):
        return error(429, "try_later")
    uid = await identity.redeem(data.code.get_secret_value(), "login")
    if not uid:
        return error(401, "invalid_code")
    async with request.app.state.db.acquire() as conn:
        account = await cabinet.account(conn, uid)
        if not account.user["tg_id"]:
            raise PermissionError
    return await issue_session(uid)


@router.post("/auth/email/code")
async def email_code(data: EmailRequest, request: Request):
    email = identity.address(data.email)
    session = ""
    if data.intent == "link":
        session = request.cookies.get(config.SESSION_COOKIE_NAME, "")
        if not await auth.read_session(request) or not auth.recent_session(session):
            return error(401, "reauthenticate")
    if await limited(request, email, sending=True):
        return error(429, "try_later")
    try:
        challenge = await identity.send_code(email, session)
    except mail.MailError:
        return error(503, "mail_unavailable")
    return {"challenge": challenge, "expires_in": identity.EMAIL_TTL}


@router.post("/auth/register")
async def register(data: EmailConfirmation, request: Request):
    email = identity.address(data.email)
    if await limited(request, email):
        return error(429, "try_later")
    password = data.password.get_secret_value()
    if len(password) < 10 or len(password.encode()) > 72:
        return error(422, "password_length")
    if not await identity.verify_code(email, "", data.challenge, data.code.get_secret_value()):
        return error(401, "invalid_code")
    password_hash = await auth.hash_password_async(password)
    uid = await accounts.register(request.app.state.db, email, password_hash)
    return await issue_session(uid)


@router.post("/auth/logout")
async def logout(request: Request):
    await auth.revoke_session(request.cookies.get(config.SESSION_COOKIE_NAME, ""))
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
SubscriptionID = Annotated[int | None, Query(gt=0, lt=2**63)]
ItemID = Annotated[int, Path(gt=0, lt=2**63)]


@router.post("/auth/link/email")
async def link_email(data: EmailConfirmation, request: Request, account: Account):
    if not account.user["tg_id"] or account.user["email"]:
        raise ValueError("Already linked")
    session = request.cookies.get(config.SESSION_COOKIE_NAME, "")
    if not auth.recent_session(session):
        return error(401, "reauthenticate")
    email = identity.address(data.email)
    if await limited(request, email):
        return error(429, "try_later")
    password = data.password.get_secret_value()
    if len(password.encode()) > 72:
        return error(422, "password_length")
    if not await identity.verify_code(email, session, data.challenge, data.code.get_secret_value()):
        return error(401, "invalid_code")
    uid = await accounts.combine(account.conn, session=session, actor=account.uid, telegram_uid=account.uid,
                                 email=email, password=password, new_email_allowed=True)
    return await issue_session(uid)


@router.post("/auth/link/telegram")
async def link_telegram(data: LinkTelegram, request: Request, account: Account):
    email = account.user["email"]
    if not email or account.user["tg_id"]:
        raise ValueError("Already linked")
    if await limited(request, email):
        return error(429, "try_later")
    password = data.password.get_secret_value()
    if len(password.encode()) > 72:
        return error(422, "password_length")
    tg = await identity.redeem(data.code.get_secret_value(), "link")
    if not tg:
        return error(401, "invalid_code")
    uid = await accounts.combine(account.conn, session=request.cookies[config.SESSION_COOKIE_NAME],
                                 actor=account.uid, telegram_uid=tg, email=email, password=password,
                                 new_email_allowed=False)
    return await issue_session(uid)


@router.get("/tariffs")
async def tariffs(request: Request):
    async with request.app.state.db.acquire() as conn:
        return await cabinet.catalogue(conn)


@router.get("/profile")
async def profile(account: Account):
    return await account.profile()


@router.post("/orders/preview")
async def preview(data: Selection, account: Account, subscription_id: SubscriptionID = None):
    return await account.price(data, subscription_id=subscription_id)


@router.post("/orders")
async def create(data: Checkout, account: Account, subscription_id: SubscriptionID = None):
    return await account.price(data, subscription_id=subscription_id)


@router.get("/orders")
async def recent(account: Account, offset: Annotated[int, Query(ge=0, lt=2**31)] = 0):
    return await account.orders(offset)


@router.get("/orders/{order_id}")
async def order(order_id: UUID, account: Account):
    return await account.order(order_id)


@router.post("/orders/{order_id}/cancel")
async def cancel(order_id: UUID, account: Account):
    return await account.cancel(order_id)


@router.post("/subscription/auto-renew")
async def auto_renew(data: Renewal, account: Account, subscription_id: SubscriptionID = None):
    return await account.renewal(data.enabled, subscription_id=subscription_id)


@router.post("/subscription/link")
async def link(account: Account, subscription_id: SubscriptionID = None):
    return await account.link(subscription_id=subscription_id)


@router.post("/subscription/link/reissue")
async def reissue(account: Account, subscription_id: SubscriptionID = None):
    return await account.link(renew=True, subscription_id=subscription_id)


@router.get("/devices")
async def devices(account: Account, subscription_id: SubscriptionID = None):
    return await account.devices(subscription_id=subscription_id)


@router.post("/devices")
async def manage(data: DeviceAction, account: Account, subscription_id: SubscriptionID = None):
    return await account.manage(data, subscription_id=subscription_id)


@router.get("/referrals")
async def referrals(account: Account):
    return await account.referrals()


@router.get("/referrals/history")
async def referral_history(account: Account, offset: Annotated[int, Query(ge=0, lt=2**31)] = 0):
    return await account.referral_history(offset)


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
