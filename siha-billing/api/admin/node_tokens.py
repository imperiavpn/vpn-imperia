"""admin/node_tokens.py — токены заведения нод (2.2).

Показ токенов раздачи (каталоги `/<APPAZ_PUBLISH_DIR_BASE>/<TOKEN>/` на мастере),
пер-токен тумблер «подключать ноду к мастеру по SSH» (enroll_ssh → publish.sh
`PUBLISH_PUBKEY`), и кнопка «Опубликовать» = то, что владелец делает руками
циклом `for T in … ; do … publish.sh; done`.

Чистая логика (валидация токена, сборка env/путей, слияние FS↔БД) — в
`stores.node_tokens` (тест=бой). Здесь — HTTP + файловая система + подпроцесс.
publish.sh запускается фиксированным argv (`bash <script>`) с env-словарём
(без shell) — токен строго hex, инъекции в путь/URL нет.
"""
from __future__ import annotations

import asyncio
import hashlib
import re
from pathlib import Path
import os
import shutil

from fastapi import APIRouter, Request

from api.admin._common import (
    _is_authed,
    _need_login_json,
    audit_log,
    config,
    log,
    verify_admin_password,
)
from core import git_account, mail
from stores import node_token_auth as nta
from stores import node_tokens as nt

router = APIRouter(prefix="/admin", tags=["admin"])


def _scan_fs_tokens(dir_base: str) -> list[str]:
    """Имена под-каталогов базы раздачи, похожие на токены. fail-soft → []."""
    out = []
    try:
        with os.scandir(dir_base) as it:
            for e in it:
                if e.is_dir() and nt.valid_token(e.name):
                    out.append(e.name)
    except Exception as e:  # noqa: BLE001
        log.warning("scan appaz publish dir %s: %s", dir_base, e)
    return out


def _has_pubkey(dir_base: str, token: str) -> bool:
    try:
        return os.path.isfile(os.path.join(dir_base, token, "backend_node_key.pub"))
    except Exception:  # noqa: BLE001
        return False


@router.get("/api/node-tokens")
async def api_node_tokens_list(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    dir_base = config.APPAZ_PUBLISH_DIR_BASE
    from stores import project_settings
    url_base = await project_settings.publish_base(request.app.state.db)
    fs = _scan_fs_tokens(dir_base)
    async with request.app.state.db.acquire() as conn:
        db_rows = await nt.list_db(conn)
        default = await nt.get_agent_default(conn)
    releases = nt.agent_releases(db_rows, dir_base, url_base)
    items = nt.merge_tokens(fs, db_rows)
    for d in items:
        ref = nt.agent_ref(d["token"])
        d["agent_ref"] = ref if ref in releases else None
        d["has_pubkey"] = _has_pubkey(dir_base, d["token"])
        # Команда ноды — через пер-токен base_url (deploy-домен), иначе глобальный.
        if not (d.get("base_url") or url_base):
            d["oneliner"] = "Настройте адрес раздачи в разделе «Настройка проекта»."
            continue
        d["oneliner"] = nt.oneliner(d.get("base_url") or url_base, d["token"])
        boot = Path(dir_base)/d["token"]/"bootstrap.sh"
        if boot.is_file() and not boot.is_symlink():
            pin = hashlib.sha256(boot.read_bytes()).hexdigest()
            url = nt.publish_url(d.get("base_url") or url_base, d["token"])
            if nt.valid_base_url(url) and url.startswith("https://"):
                d["oneliner"] = (f'f=$(mktemp) && curl -q -fsS {url}/bootstrap.sh -o "$f" && '
                                  f'echo "{pin}  $f" | sha256sum -c - && bash "$f"; rc=$?; rm -f "$f"; (exit "$rc")')
    return {"status": "ok", "items": items, "agent_default": default,
            "dir_base": dir_base, "url_base": url_base,
            "repo_dir": config.APPAZ_REPO_DIR}


@router.post("/api/node-token/agent-default")
async def api_agent_default(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    if not isinstance(data, dict) or "ref" not in data:
        return {"status": "error", "msg": "Выберите токен или автоматический режим."}
    async with request.app.state.db.acquire() as conn:
        try:
            from stores import project_settings
            await nt.set_agent_default(conn, data["ref"], config.APPAZ_PUBLISH_DIR_BASE,
                                       await project_settings.publish_base(conn))
        except ValueError as exc:
            return {"status": "error", "msg": str(exc)}
        await audit_log.log_action(conn, audit_log.admin_who(request), "node_token.agent_default",
                                   details={"automatic": data["ref"] is None})
    return {"status": "ok"}


@router.post("/api/node-token/toggle")
async def api_node_token_toggle(request: Request):
    """Сохранить метку + тумблер enroll_ssh токена (не публикует — только метаданные)."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    token = (data.get("token") or "").strip().lower()
    if not nt.valid_token(token):
        return {"status": "error", "msg": "Неверный токен"}
    enroll = bool(data.get("enroll_ssh", True))
    label = data.get("label") or ""
    base_url = (data.get("base_url") or "").strip()
    if not nt.valid_base_url(base_url):
        return {"status": "error", "msg": "Неверный BASE_URL (ожидается https://host[/path])"}
    async with request.app.state.db.acquire() as conn:
        await nt.upsert(conn, token, label=label, enroll_ssh=enroll, base_url=base_url)
        await audit_log.log_action(
            conn, audit_log.admin_who(request), "node_token.toggle",
            target=f"token={token[:8]}", details={"enroll_ssh": enroll,
                                                   "base_url": base_url[:120]})
    return {"status": "ok"}


_PUBLISH_ERRORS = {
    "script": "Не найден скрипт публикации или шаблон bootstrap.",
    "invalid_url": "Проверьте HTTPS-адрес раздачи и домен мастера.",
    "key": "Публичный SSH-ключ не найден или не прошёл проверку.",
    "checksum": "Контрольная сумма deploy.sh не совпала.",
    "source": "Проверьте наличие файлов установщика и права чтения.",
    "permissions": "Проверьте права службы на каталог раздачи и файлы установщика.",
    "space": "Недостаточно места для публикации.",
    "timeout": "Публикация не завершилась за 120 секунд. Проверьте состояние раздачи.",
    "launch": "Не удалось запустить публикацию. Проверьте параметры и доступность скрипта.",
    "unknown": "Сборка комплекта не завершена. Проверьте исходные файлы и каталог раздачи.",
}


def _publish_result(token, pull, rc, raw=b"", *, failure=None):
    """Use a fixed public vocabulary, never pass through even a fragment of stderr."""
    ref = nt.agent_ref(token)[:10]
    text = git_account.strip_ansi(raw.decode("utf-8", "replace"))
    if not failure and rc == 0:
        note = "Git pull выполнен. " if pull else ""
        return {"ref": ref, "ok": True, "rc": 0, "code": "ok",
                "output": note + "Опубликован проверенный комплект установки."}
    marker = re.search(r"^Git \[([a-z_]+)\] ", text, re.MULTILINE)
    git_error = None
    if not failure and pull and marker:
        git_error = marker[1] if marker[1] in git_account.MESSAGES else "unknown"
    if not failure and not git_error:
        # Without an active profile the system Git runs directly.
        if pull and re.search(r"^(?:fatal:|error:|CONFLICT |git:)", text, re.MULTILINE):
            git_error = git_account.classify(text)
        else:
            for hint, category in (("Шаблон ", "script"), ("Публичный ключ", "key"),
                                   ("SHA256 deploy.sh", "checksum"), ("Требуется HTTPS", "invalid_url"),
                                   ("Недоступен ", "source"), ("не найден — сначала", "source"),
                                   ("Permission denied", "permissions"), ("Read-only file system", "permissions"),
                                   ("No space left", "space")):
                if hint in text:
                    failure = category
                    break
    if git_error:
        code = "git_" + git_error
        message = "Git pull. " + git_account.MESSAGES[git_error]
    else:
        code = "publish_" + (failure or "unknown")
        message = _PUBLISH_ERRORS[failure or "unknown"]
    log.warning("node_token.publish failed ref=%s pull=%s code=%s rc=%s", ref, pull, code, rc)
    return {"ref": ref, "ok": False, "rc": rc, "code": code, "output": message}


async def _run_publish(token: str, enroll_ssh: bool, pull: bool, base_url: str = "", *, master=None) -> dict:
    """Run a single release. Keep all process output inside the diagnostic boundary."""
    script = nt.publish_script(config.APPAZ_REPO_DIR)
    if not os.path.isfile(script):
        return _publish_result(token, pull, None, failure="script")
    try:
        bu = (base_url or "").strip()
        if master is None:
            master = config.APPAZ_PUBLISH_BASE_URL
        if not (bu or master):
            return _publish_result(token, pull, None, failure="invalid_url")
        env = {**os.environ, "NO_COLOR": "1", **nt.publish_env(
            token, repo_dir=config.APPAZ_REPO_DIR, dir_base=config.APPAZ_PUBLISH_DIR_BASE,
            url_base=bu or master, enroll_ssh=enroll_ssh, pull=pull,
            master_api_host=nt.host_of(bu) if bu else config.EDGE_MASTER_ADDR)}
        proc = await asyncio.create_subprocess_exec(
            "bash", script, env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=120)
        except TimeoutError:
            if proc.returncode is None:
                proc.kill()
            return _publish_result(token, pull, None, failure="timeout")
        return _publish_result(token, pull, proc.returncode, out or b"")
    except PermissionError:
        return _publish_result(token, pull, None, failure="permissions")
    except ValueError:
        return _publish_result(token, pull, None, failure="invalid_url")
    except Exception:
        return _publish_result(token, pull, None, failure="launch")


@router.post("/api/node-token/publish")
async def api_node_token_publish(request: Request):
    """Опубликовать раздачу (тарбол+bootstrap+pubkey по тумблеру) для одного токена
    или всех. Эквивалент ручного цикла `for T in …; do … publish.sh; done`."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    pull = bool(data.get("pull"))
    one = (data.get("token") or "").strip().lower()
    # Список токенов: один заданный ИЛИ все найденные на FS.
    if one:
        if not nt.valid_token(one):
            return {"status": "error", "msg": "Неверный токен"}
        tokens = [one]
    else:
        tokens = _scan_fs_tokens(config.APPAZ_PUBLISH_DIR_BASE)
    if not tokens:
        return {"status": "error", "msg": "Нет токенов для публикации"}
    async with request.app.state.db.acquire() as conn:
        db_rows = await nt.list_db(conn)
        from stores import project_settings
        master = await project_settings.publish_base(conn)
    meta = {r["token"]: r for r in db_rows}
    results = []
    for t in tokens:
        r = meta.get(t) or {}
        results.append(await _run_publish(
            t, bool(r.get("enroll_ssh", True)), pull,
            base_url=(r.get("base_url") or ""), master=master))
    async with request.app.state.db.acquire() as conn:
        await audit_log.log_action(
            conn, audit_log.admin_who(request), "node_token.publish",
            target=f"tokens={len(tokens)}",
            details={"ok": sum(1 for r in results if r["ok"]), "pull": pull,
                     "failures": [{k: r[k] for k in ("ref", "code", "rc")} for r in results if not r["ok"]]})
    return {"status": "ok", "results": results}


@router.post("/api/node-token/create")
async def api_node_token_create(request: Request):
    """Создать НОВЫЙ токен заведения: сгенерировать hex, записать метаданные и опубликовать
    раздачу (тарбол+bootstrap+pubkey). Возвращает токен + команду ноды."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    label = data.get("label") or ""
    enroll = bool(data.get("enroll_ssh", True))
    base_url = (data.get("base_url") or "").strip()
    if not nt.valid_base_url(base_url):
        return {"status": "error", "msg": "Неверный BASE_URL (ожидается https://host[/path])"}
    from stores import project_settings
    master = await project_settings.publish_base(request.app.state.db)
    if not (base_url or master):
        return {"status":"error","msg":"Укажите адрес раздачи в настройках проекта или токена."}
    # Новый токен, уникальный по FS (на случай астрономической коллизии).
    existing = set(_scan_fs_tokens(config.APPAZ_PUBLISH_DIR_BASE))
    token = nta.gen_token()
    while token in existing:
        token = nta.gen_token()
    async with request.app.state.db.acquire() as conn:
        await nt.upsert(conn, token, label=label, enroll_ssh=enroll, base_url=base_url)
    pub = await _run_publish(token, enroll, pull=False, base_url=base_url, master=master)
    async with request.app.state.db.acquire() as conn:
        await audit_log.log_action(
            conn, audit_log.admin_who(request), "node_token.create",
            target=f"token={token[:8]}", details={"ok": pub["ok"]})
    return {"status": "ok", "token": token,
            "oneliner": nt.oneliner(base_url or master, token),
            "publish": pub}


@router.post("/api/node-token/delete")
async def api_node_token_delete(request: Request):
    """Удалить токен: снести каталог раздачи (revoke bootstrap+реле) + метаданные/подтверждения."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    token = (data.get("token") or "").strip().lower()
    if not nt.valid_token(token):
        return {"status": "error", "msg": "Неверный токен"}
    # valid_token = строго hex → в путь попадает только hex (анти-traversal).
    pub_dir = nt.publish_dir(config.APPAZ_PUBLISH_DIR_BASE, token)
    try:
        shutil.rmtree(pub_dir, ignore_errors=True)
    except Exception as e:  # noqa: BLE001
        log.warning("rmtree token dir %s: %s", pub_dir, e)
    async with request.app.state.db.acquire() as conn:
        await nt.delete_token(conn, token)
        await audit_log.log_action(
            conn, audit_log.admin_who(request), "node_token.delete",
            target=f"token={token[:8]}", details={})
    return {"status": "ok"}


@router.post("/api/node-token/password/request")
async def api_node_token_password_request(request: Request):
    """Запросить смену пароля токена: kind set|reset|remove. set/remove требуют ПОВТОРНОГО ввода
    админ-пароля (чувствительно), reset — только сессия (recovery). Присылает на ADMIN_EMAIL
    одноразовую ссылку подтверждения — пароль применяется ТОЛЬКО по клику (24ч)."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    token = (data.get("token") or "").strip().lower()
    kind = (data.get("kind") or "").strip()
    if not nt.valid_token(token):
        return {"status": "error", "msg": "Неверный токен"}
    if not nta.valid_kind(kind):
        return {"status": "error", "msg": "Неверное действие"}
    # Доступность почты — иначе ссылку не доставить.
    if not config.ADMIN_EMAIL or not mail.is_configured():
        return {"status": "error", "msg": "Email не настроен (ADMIN_EMAIL / backend почты)"}
    base = (config.CABINET_BASE_URL or "").rstrip("/")
    if not base:
        return {"status": "error", "msg": "CABINET_BASE_URL не задан — некуда вести ссылку"}
    # set/remove — повторный админ-пароль; reset — восстановление без него.
    if kind in ("set", "remove"):
        if not verify_admin_password(data.get("admin_password") or ""):
            return {"status": "error", "msg": "Неверный пароль админки"}
    new_hash = None
    if kind in ("set", "reset"):
        pw = str(data.get("new_password") or "")
        if len(pw) < 6:
            return {"status": "error", "msg": "Пароль токена — минимум 6 символов"}
        new_hash = nta.hash_password(pw)
    confirm_id = nta.gen_confirm_id()
    link = f"{base}/api/node-token/pw-confirm?id={confirm_id}"
    async with request.app.state.db.acquire() as conn:
        await nt.purge_expired_confirms(conn)
        await nt.create_confirm(conn, confirm_id, token, kind, new_hash, nta.CONFIRM_TTL_SEC)
    try:
        await mail.send_node_token_pw_confirm(config.ADMIN_EMAIL, link, kind)
    except mail.MailError as e:
        return {"status": "error", "msg": f"Письмо не отправлено: {e}"}
    async with request.app.state.db.acquire() as conn:
        await audit_log.log_action(
            conn, audit_log.admin_who(request), "node_token.password_request",
            target=f"token={token[:8]}", details={"kind": kind})
    return {"status": "ok", "msg": f"Письмо отправлено на {config.ADMIN_EMAIL} — подтвердите по ссылке"}
