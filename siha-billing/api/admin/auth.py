"""Owner-only login, mandatory password enrollment and system controls."""
import asyncio
import ipaddress
import re

from fastapi import APIRouter, Request
from stores import project_settings as project
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from core import config, owner, services, ratelimit, security_utils, mail, git_account
from api.admin._common import (
    COOKIE_NAME, DASHBOARD_HTML, LOGIN_HTML, PENDING_COOKIE_NAME, _is_authed,
    _issue_2fa_challenge, _verify_2fa_code, _need_login_json,
)

router = APIRouter(prefix="/admin")
BRIDGE = "imperia_link"
SETUP = "imperia_setup"
ACTIVATE = "imperia_email"


def error(msg, status=400):
    return JSONResponse({"status": "error", "msg": msg}, status_code=status)


def success(cookie=None, value=None, ttl=300, **params):
    response = JSONResponse({"status": "ok", **params})
    if cookie:
        response.set_cookie(cookie, value, max_age=ttl, httponly=True, secure=True,
                            samesite="strict", path="/admin")
    return response


def session(ip, agent):
    with owner.db(True) as c:
        if not owner.permitted(c, ip) or not owner.current(c)["hash"]:
            return error("Доступ закрыт.", 403)
        token = owner.issue(c, "session", ip, owner.SESSION, agent=agent)
    return success(COOKIE_NAME, token, owner.SESSION)


def reauth(request, status, message):
    if status == 401 and request.url.path in ("/admin", "/admin/"):
        response = RedirectResponse("/admin/login", 302)
    else:
        response = error(message, status)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Imperia-Reauth"] = "1"
    response.delete_cookie(COOKIE_NAME, path="/admin", secure=True, httponly=True, samesite="strict")
    return response


async def access(request, call_next):
    path = request.url.path
    if not (path == "/admin" or path.startswith("/admin/")):
        return await call_next(request)
    peer = request.client.host if request.client else ""
    if peer not in ("127.0.0.1", "::1"):
        return error("Вход только через HTTPS.", 403)
    try:
        source = ipaddress.ip_address(request.headers.get("x-real-ip", ""))
    except ValueError:
        return error("Адрес не определён.", 403)
    bad_origin = (request.method not in ("GET", "HEAD") and
                  request.headers.get("origin") != "https://" + config.MAIN_DOMAIN)
    agents = request.headers.getlist("user-agent")
    agent = owner.digest(agents[0]) if len(agents) == 1 and agents[0].strip() else None
    token = request.cookies.get(COOKIE_NAME, "")
    setup_ticket = request.cookies.get(SETUP, "")
    # A bridge only supplies the address of the authenticated SSH connection.
    bridge = path == "/admin/bridge" and source.is_loopback
    with owner.db(True) as c:
        if bridge and request.method == "POST" and not bad_origin:
            ip = owner.lookup(c, "link", request.headers.get("x-owner-link", ""), True)
        elif source.is_loopback:
            ip = owner.lookup(c, "bridge", request.cookies.get(BRIDGE, ""))
        else:
            ip = str(source)
        authenticated = owner.valid_ticket(c, "session", token, ip, agent)
        if setup_ticket:
            owner.valid_ticket(c, "setup", setup_ticket, ip, agent)
        if bad_origin:
            return error("Запрос отклонён.", 403)
        if not agent:
            return reauth(request, 403, "Для входа нужен User-Agent.")
        if bridge and request.method == "GET":
            return HTMLResponse(project.admin_html(LOGIN_HTML), headers={"Cache-Control": "no-store"})
        if not ip or not owner.permitted(c, ip):
            return reauth(request, 403, "IP не разрешён или ссылка истекла. Проверьте доступ и войдите заново.")
        if bridge:
            if request.method != "POST":
                return error("Запрос отклонён.", 405)
            return success(BRIDGE, owner.issue(c, "bridge", ip, owner.SESSION), owner.SESSION)
        request.state.owner_ip = ip
        request.state.owner_agent = agent
        request.state.owner_authenticated = authenticated
        if not authenticated and path not in (
            "/admin/login", "/admin/setup", "/admin/verify-code", "/admin/logout"
        ):
            return reauth(request, 401, "Сеанс завершён. Войдите заново.")
    # Existing audit and password checks must see the same IP in a tunnel.
    headers = [(k, v) for k, v in request.scope["headers"] if k not in (b"x-real-ip", b"x-forwarded-for")]
    request.scope["headers"] = headers + [(b"x-real-ip", ip.encode()), (b"x-forwarded-for", ip.encode())]
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("")
@router.get("/")
async def home(request: Request):
    return HTMLResponse(project.admin_html(DASHBOARD_HTML))


@router.get("/login")
@router.get("/verify-code")
@router.get("/setup")
async def login_page(request: Request):
    if _is_authed(request):
        return RedirectResponse("/admin", 302)
    return HTMLResponse(project.admin_html(LOGIN_HTML))


async def limited(ip, name="admin_login"):
    result = await ratelimit.check(name, ip)
    if not result.allowed:
        return error(f"Слишком много попыток. Повторите через {result.retry_after} сек.", 429)


@router.post("/login")
async def login(request: Request, data: dict):
    ip = request.state.owner_ip
    if blocked := await limited(ip):
        return blocked
    password = data.get("password")
    if not isinstance(password, str) or not password or len(password) > 128:
        return error("Введите пароль.")
    with owner.db() as c:
        row = owner.current(c)
    if not row["hash"]:
        ticket = owner.begin_setup(ip, password, request.state.owner_agent)
        if ticket:
            return success(SETUP, ticket, owner.SETUP, next="setup")
    # A short-lived SSH ticket replaces only the password. Keep the same limiter,
    # optional email verification and IP/User-Agent session binding.
    elif ((password.startswith(owner.ENTRY_PREFIX) and
           await asyncio.to_thread(owner.consume_entry, ip, password))
          or await security_utils.admin_password_check_async(password, row["hash"])):
        await ratelimit.reward("admin_login", ip)
        if row["email"]:
            return await send_code(ip + "|" + request.state.owner_agent, row["email"], PENDING_COOKIE_NAME)
        return session(ip, request.state.owner_agent)
    await ratelimit.penalty("admin_login", ip, severity="auth_fail")
    return error("Проверьте пароль или запросите новый одноразовый код.", 403)


@router.post("/setup")
async def setup(request: Request, data: dict):
    ip = request.state.owner_ip
    ticket = request.cookies.get(SETUP, "")
    with owner.db(True) as c:
        if not owner.valid_ticket(c, "setup", ticket, ip, request.state.owner_agent):
            return error("Сначала войдите по одноразовому паролю.", 403)
    value = data.get("password")
    if (not isinstance(value, str) or len(value.strip()) < 12 or len(value.encode()) > 72
            or re.fullmatch("[a-f0-9]{64}", value)):
        return error("Придумайте новый пароль от 12 символов, максимум 72 байта.")
    if data.get("confirm") != value:
        return error("Пароли не совпадают.")
    hashed = await asyncio.to_thread(security_utils.admin_password_to_hash, value)
    try:
        token = owner.finish_setup(ip, ticket, hashed, request.state.owner_agent)
    except ValueError as exc:
        return error(str(exc), 403)
    r = success(COOKIE_NAME, token, owner.SESSION)
    r.delete_cookie(SETUP, path="/admin")
    return r


async def send_code(ip, email, cookie):
    if not mail.is_configured():
        return error("Сначала подключите почтовый сервис.")
    try:
        nonce = await _issue_2fa_challenge(ip, email)
    except Exception:
        return error("Не удалось отправить код. Проверьте настройки почты.", 503)
    return success(cookie, nonce, 300, next="verify")


@router.post("/verify-code")
async def verify(request: Request, data: dict):
    ip = request.state.owner_ip
    if blocked := await limited(ip, "admin_2fa"):
        return blocked
    ok, msg = _verify_2fa_code(request.cookies.get(PENDING_COOKIE_NAME, ""), str(data.get("code", "")), ip + "|" + request.state.owner_agent)
    if not ok:
        return error(msg, 403)
    r = session(ip, request.state.owner_agent)
    r.delete_cookie(PENDING_COOKIE_NAME, path="/admin")
    return r


@router.get("/logout")
async def logout(request: Request):
    with owner.db(True) as c:
        c.execute("DELETE FROM tickets WHERE key=?", (owner.digest(request.cookies.get(COOKIE_NAME, "")),))
    r = RedirectResponse("/admin/login", 302)
    for name in (COOKIE_NAME, PENDING_COOKIE_NAME, ACTIVATE, SETUP):
        r.delete_cookie(name, path="/admin")
    return r


@router.get("/api/system/owner")
async def overview(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    from api.admin import proxies
    nodes = await proxies.registry.overview(request.app.state.db) if hasattr(request.app.state,"db") else []
    with owner.db() as c:
        return success(google_redirect=project.values()["cabinet_url"].rstrip("/")+"/google/callback",cf_warning=proxies.routes.CF_WARNING,proxies=nodes,extra_routes=proxies.settings(c),ip=request.state.owner_ip, networks=owner.networks(c),
                       email=owner.current(c)["email"], catalog={**services.CATALOG, "custom": services.CUSTOM},
                       linked_names={k:project.values()[k] for k in ("bot_username","support_bot_username")},
                       services=services.public(c))


@router.post("/api/system/owner")
async def manage(request: Request, data: dict):
    if not _is_authed(request):
        return _need_login_json()
    ip = request.state.owner_ip
    action = data.get("action")
    from api.admin import proxies
    from core import service_routes, audit_log
    route_change = None
    who = "admin@" + ip
    try:
        if action=="proxy":
            await proxies.operate(request.app.state.db,data,who)
            return success()
        if action=="service" and "route" in data:
            service_routes.confirm(data.get("kind"),data["route"],data.get("confirm_cf_proxy"))
        if action == "service" and data.get("op") == "test" and data.get("kind") in ("cloudflare", "install-log"):
            from core.node_cloudflare import Cloudflare, profile, notify
            values = data.get("values") or {}
            if not isinstance(values, dict):
                return error("Проверьте данные.")
            account = await asyncio.to_thread(profile, data["kind"], values)
            if data["kind"] == "cloudflare":
                msg, zones = await Cloudflare(account,route=data.get("route")).probe()
                return success(msg=msg, zones=zones)
            await notify(account, "VPN Imperia · Тест уведомлений установки нод", route=data.get("route"))
            return success(msg="Тестовое сообщение отправлено.")
        if action == "service" and data.get("kind") == "git" and data.get("op") == "test":
            with owner.db() as c:
                row = c.execute("SELECT kind, data FROM integrations WHERE kind='git'").fetchone()
                saved = services.decode(row) if row else None
            try:
                profile = git_account.profile(data.get("values", saved), saved, probe=True)
                branch = await asyncio.to_thread(git_account.execute, profile, "ls-remote", route=data.get("route"))
            except (OSError, asyncio.TimeoutError):
                return error(git_account.FAILURE)
            return success(branch=branch, msg=("Ветка доступна для чтения." if profile["secret"] else
                                "Ветка доступна публично. Авторизация не проверялась."))
        if action == "email-start":
            if blocked := await limited(ip, "admin_2fa"):
                return blocked
            email = services.email(str(data.get("email", "")).strip())
            # Bind the challenge to the target mailbox as well as this client.
            return await send_code(ip + "|" + request.state.owner_agent + "|" + email, email, ACTIVATE)
        with owner.db(True) as c:
            if not owner.valid_ticket(c, "session", request.cookies.get(COOKIE_NAME, ""), ip, request.state.owner_agent):
                return _need_login_json()
            if action in ("add", "remove"):
                owner.whitelist(c, ip, str(data.get("network", "")), action == "remove")
            elif action in ("email-enable", "email-disable"):
                email = ""
                if action == "email-enable":
                    email = services.email(str(data.get("email", "")).strip())
                    ok, msg = _verify_2fa_code(request.cookies.get(ACTIVATE, ""),
                                               str(data.get("code", "")), ip + "|" + request.state.owner_agent + "|" + email)
                    if not ok:
                        return error(msg, 403)
                    if not mail.is_configured():
                        return error("Подключите почту заново.")
                c.execute("UPDATE owner SET email=?", (email,))
                c.execute("DELETE FROM tickets WHERE purpose='session' AND key<>?",
                          (owner.digest(request.cookies[COOKIE_NAME]),))
            elif action == "service":
                key = services.update(c, str(data.get("kind")), str(data.get("op")), data.get("values"))
                if key and "route" in data:
                    route_change = key, proxies.save_route(c,key,data["route"],confirmed=data.get("confirm_cf_proxy")), data["route"]
            elif action=="route" and data.get("kind") in service_routes.EXTRA:
                key = data["kind"]
                route_change = key, proxies.save_route(c,key,data.get("route")), data.get("route")
            else:
                return error("Неизвестное действие.")
        if action == "service" and data.get("op") in ("save", "clear", "delete"):
            services.prune()
        if route_change and route_change[1]!=route_change[2]:
            key, old, new = route_change
            await audit_log.log_action_bounded(request.app.state.db,who,"service.route_changed",
                                               target=key,details={"from":old,"to":new})
    except ValueError as exc:
        return error(str(exc))
    return success()
