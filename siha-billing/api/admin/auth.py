"""admin/auth.py — роуты группы «auth».

Автоматически сгенерирован scratchpad/split_admin_panel.py из старого
моно-файла api/admin_panel.py. Не менять руками — при следующем распиле
будет перезаписан. Правки роутов делать здесь напрямую — скрипт больше
не должен запускаться повторно.
"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from core import imperia, metrics, ratelimit
from core.admin_access import READ_ONLY
from stores import admin_access

from api.admin._common import (
    ADMIN_2FA_TTL_SECONDS,
    COOKIE_NAME,
    OWNER_TTL,
    revoke_owner_session,
    DASHBOARD_HTML,
    LOGIN_HTML,
    NO_PASSWORD_HTML,
    PENDING_COOKIE_NAME,
    VERIFY_CODE_HTML,
    _admin_pwd_hash,
    _admin_tier,
    _is_authed,
    _issue_2fa_challenge,
    _real_ip,
    _session_token,
    _verify_2fa_code,
    log,
    mail,
    security_utils,
)

router = APIRouter(prefix="/admin", tags=["admin"])


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
async def admin_home(request: Request):
    if not _admin_pwd_hash:
        return HTMLResponse(NO_PASSWORD_HTML, status_code=500)
    if not _is_authed(request):
        return RedirectResponse(url="/admin/login", status_code=302)
    if request.state.admin.role == READ_ONLY:
        page = Path(__file__).resolve().parents[2] / "frontend/admin_reader.html"
        return HTMLResponse(page.read_text(encoding="utf-8"))
    return HTMLResponse(DASHBOARD_HTML)

@router.get("/login", response_class=HTMLResponse)
async def admin_login_page(request: Request):
    if _is_authed(request):
        return RedirectResponse(url="/admin", status_code=302)
    return HTMLResponse(LOGIN_HTML)

@router.post("/login")
async def admin_login(request: Request):
    if not _admin_pwd_hash:
        return JSONResponse(
            {"status": "error",
             "msg": "Вход недоступен."},
            status_code=500,
        )
    ip = _real_ip(request)
    tier = _admin_tier(request)
    if not ip or (request.url.hostname != imperia.HOST and tier != 2):
        return JSONResponse({"status": "disabled"}, status_code=403)
    # Sprint 2.A: Redis token-bucket + adaptive reputation. fail_mode=closed —
    # при недоступном Redis админка отвечает 503 (важнее блокировать брутфорс
    # чем сохранить UX задержек).
    result = await ratelimit.check("admin_login", ip)
    if not result.allowed:
        await ratelimit.penalty("admin_login", ip, severity="block")
        metrics.rate_limited_total.labels(endpoint="admin_login").inc()
        metrics.login_attempts_total.labels(source="admin", result="rate_limited").inc()
        return JSONResponse(
            {"status": "error",
             "msg": f"Слишком много попыток. Попробуйте через {result.retry_after} сек."},
            status_code=429,
            headers={"Retry-After": str(result.retry_after)},
        )
    try:
        data = await request.json()
    except Exception:
        data = {}
    if not isinstance(data, dict) or not isinstance(data.get("password"), str):
        return JSONResponse({"status": "error", "msg": "Введите пароль."}, status_code=400)
    # Sprint 2.C.1: bcrypt-проверка вместо hmac (constant-time + brute-resistant)
    if not await security_utils.admin_password_check_async(
            str(data.get("password", "")), _admin_pwd_hash):
        await ratelimit.penalty("admin_login", ip, severity="auth_fail")
        metrics.login_attempts_total.labels(source="admin", result="wrong_password").inc()
        return JSONResponse({"status": "error", "msg": "Неверный пароль"}, status_code=403)
    # Sprint 2.A: reward (чистит bucket + +reputation).
    await ratelimit.reward("admin_login", ip)

    if tier == 1:
        try:
            nonce = await _issue_2fa_challenge(ip)
        except mail.MailError as e:
            log.error("admin 2FA mail failed: %s", e)
            return JSONResponse({"status": "error",
                                 "msg": "Не удалось отправить код. Попробуйте позже."},
                                status_code=500)
        except RuntimeError as e:
            log.error("admin 2FA config: %s", e)
            return JSONResponse({"status": "error", "msg": str(e)}, status_code=500)
        metrics.login_attempts_total.labels(source="admin", result="2fa_pending").inc()
        resp = JSONResponse({"status": "2fa_required", "msg": "Код отправлен на email"})
        # pending-кука: подписанный nonce. Сама по себе доступ не даёт.
        resp.set_cookie(PENDING_COOKIE_NAME, nonce,
                        httponly=True, samesite="strict", path="/admin",
                        max_age=ADMIN_2FA_TTL_SECONDS)
        return resp

    metrics.login_attempts_total.labels(source="admin", result="ok").inc()
    resp = JSONResponse({"status": "ok"})
    resp.set_cookie(COOKIE_NAME, _session_token(ip),
                    httponly=True, samesite="strict", path="/admin", max_age=OWNER_TTL,
                    secure=request.url.scheme == "https" or request.url.hostname != imperia.HOST)
    return resp

@router.get("/verify-code", response_class=HTMLResponse)
async def admin_verify_code_page(request: Request):
    """Sprint 1.D.4: страница ввода 6-значного кода после ввода пароля
    из subnet-IP. Куки pending должна быть установлена predшествующим /login."""
    if _is_authed(request):
        return RedirectResponse(url="/admin", status_code=302)
    if not request.cookies.get(PENDING_COOKIE_NAME):
        return RedirectResponse(url="/admin/login", status_code=302)
    return HTMLResponse(VERIFY_CODE_HTML)

@router.post("/verify-code")
async def admin_verify_code(request: Request):
    nonce = request.cookies.get(PENDING_COOKIE_NAME, "")
    if not nonce:
        return JSONResponse({"status": "error", "msg": "Сессия истекла, войдите заново"}, status_code=400)
    ip = _real_ip(request)
    # Отдельный bucket для 2FA — не блокирует первичный логин при подборе кода.
    result = await ratelimit.check("admin_2fa", ip)
    if not result.allowed:
        await ratelimit.penalty("admin_2fa", ip, severity="block")
        metrics.rate_limited_total.labels(endpoint="admin_2fa").inc()
        return JSONResponse({"status": "error",
                             "msg": f"Слишком много попыток. Попробуйте через {result.retry_after} сек."},
                            status_code=429, headers={"Retry-After": str(result.retry_after)})
    try:
        data = await request.json()
    except Exception:
        data = {}
    code = str(data.get("code", "")).strip()
    if not code:
        return JSONResponse({"status": "error", "msg": "Введите код из письма"}, status_code=400)
    ok, err = _verify_2fa_code(nonce, code, ip)
    if not ok:
        await ratelimit.penalty("admin_2fa", ip, severity="auth_fail")
        metrics.login_attempts_total.labels(source="admin", result="2fa_wrong").inc()
        # Если код невалиден / попыток исчерпано — чистим pending-cookie
        if "Войдите заново" in err:
            resp = JSONResponse({"status": "expired", "msg": err}, status_code=401)
            resp.delete_cookie(PENDING_COOKIE_NAME, path="/admin")
            return resp
        return JSONResponse({"status": "error", "msg": err}, status_code=403)

    metrics.login_attempts_total.labels(source="admin", result="2fa_ok").inc()
    await ratelimit.reward("admin_2fa", ip)
    await ratelimit.reward("admin_login", ip)
    resp = JSONResponse({"status": "ok"})
    resp.set_cookie(COOKIE_NAME, _session_token(ip),
                    httponly=True, samesite="strict", path="/admin", max_age=OWNER_TTL,
                    secure=request.url.scheme == "https" or request.url.hostname != imperia.HOST)
    resp.delete_cookie(PENDING_COOKIE_NAME, path="/admin")
    return resp

@router.get("/logout")
async def admin_logout(request: Request):
    token = request.cookies.get(COOKIE_NAME, "")
    if token.startswith("tg."):
        await admin_access.logout(request.app.state.db, token)
    else:
        revoke_owner_session(token)
    resp = RedirectResponse(url="/admin/login", status_code=302)
    resp.delete_cookie(COOKIE_NAME, path="/admin")
    resp.delete_cookie(PENDING_COOKIE_NAME, path="/admin")
    return resp

