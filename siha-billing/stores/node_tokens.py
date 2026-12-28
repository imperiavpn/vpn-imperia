"""Токены заведения нод (2.2) — показ в админке + публикация мастер-раздачи.

Токен = каталог раздачи nginx `/<APPAZ_PUBLISH_DIR_BASE>/<TOKEN>/` на мастере
(там лежат appaz-vpn.tar.gz + bootstrap.sh + опц. backend_node_key.pub). Нода
поднимается командой `curl -sSL <BASE_URL>/<TOKEN>/bootstrap.sh | bash`.

Этот модуль — ЧИСТАЯ логика (валидация токена, сборка путей/URL/env для
publish.sh, слияние FS-каталогов с метаданными БД) + тонкий async-CRUD над
`node_tokens` (метка + тумблер enroll_ssh). Секреты (CF/TG/pubkey) тут НЕ
хранятся — они в `/etc/appaz/node-deploy-secrets.env` на мастере.

Пер-токен тумблер `enroll_ssh` → publish.sh получает `PUBLISH_PUBKEY=1|0`:
1 — кладёт публичный backend-ключ в раздачу (нода подключится к мастеру по SSH),
0 — не кладёт (осознанно «ручная» нода без backend-SSH).
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

_TOKEN_RE = re.compile(r"^[0-9a-f]{16,64}$")


# ───────────────────────── Чистые функции (тест=бой) ─────────────────────────
def valid_token(t) -> bool:
    """Токен раздачи — hex 16..64 (как генерит владелец). Строгая проверка защищает
    от инъекции в пути/URL при публикации."""
    return bool(_TOKEN_RE.match((t or "").strip().lower()))


def publish_dir(dir_base: str, token: str) -> str:
    return f"{(dir_base or '').rstrip('/')}/{token}"


def publish_url(url_base: str, token: str) -> str:
    return f"{(url_base or '').rstrip('/')}/{token}"


_BASE_URL_RE = re.compile(r"^https?://[A-Za-z0-9.\-]+(:\d+)?(/[A-Za-z0-9._~\-/]*)?$")


def valid_base_url(u) -> bool:
    """Пер-токен BASE_URL раздачи (полная база, напр. `https://hrump.cfd/appaz-deploy`).
    Пусто → валидно (означает «глобальный APPAZ_PUBLISH_BASE_URL»). Строгая проверка
    (схема + host + опц. путь из безопасных символов) — чтобы кривой ввод не улетел в
    команду ноды `curl <BASE_URL>/…`."""
    s = str(u or "").strip()
    if not s:
        return True
    return len(s) <= 300 and bool(_BASE_URL_RE.match(s))


def host_of(url_base) -> str:
    """Голый host[:port] из URL-базы (без схемы/userinfo/пути) — для MASTER_API_HOST.
    `https://hrump.cfd/appaz-deploy` → `hrump.cfd`. Пусто → пусто."""
    s = str(url_base or "").strip()
    s = s.split("://", 1)[-1]        # убрать схему
    s = s.split("@", 1)[-1]          # убрать userinfo (на всякий)
    s = s.split("/", 1)[0]           # убрать путь
    return s.strip().strip("/")


# Keep the reference after revocation: never switch to a different release silently.
AGENT_DEFAULT_SCHEMA = """
CREATE TABLE IF NOT EXISTS node_agent_default (
    id smallint PRIMARY KEY CHECK(id=1),
    token_ref text NOT NULL CHECK(token_ref ~ '^[0-9a-f]{64}$')
)
"""


def agent_ref(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


async def get_agent_default(conn):
    return await conn.fetchval("SELECT token_ref FROM node_agent_default WHERE id=1")


async def set_agent_default(conn, ref, directory, master):
    if ref is None:
        await conn.execute("DELETE FROM node_agent_default WHERE id=1")
        return
    if not isinstance(ref, str) or ref not in agent_releases(await list_db(conn), directory, master):
        raise ValueError("Раздача недоступна. Выберите опубликованный токен с SSH-ключом.")
    await conn.execute("""INSERT INTO node_agent_default(id,token_ref) VALUES(1,$1)
        ON CONFLICT(id) DO UPDATE SET token_ref=excluded.token_ref""", ref)


def agent_releases(rows, directory, master):
    """Only complete HTTPS publications with an SSH key pinned by the bootstrap."""
    candidates = {}
    for row in rows:
        token = row["token"]
        if not valid_token(token) or not row["enroll_ssh"]:
            continue
        folder = Path(directory) / token
        boot, archive, digest, pubkey = files = [
            folder / f for f in ("bootstrap.sh", "appaz-vpn.tar.gz", "appaz-vpn.tar.gz.sha256", "backend_node_key.pub")
        ]
        if folder.is_symlink() or any(f.is_symlink() or not f.is_file() for f in files):
            continue
        url = publish_url(row.get("base_url") or master, token)
        if not url.startswith("https://") or not valid_base_url(url) or host_of(url) != host_of(master):
            continue
        try:
            checksum = digest.read_text().strip()
            bootstrap = boot.read_text()
            key = pubkey.read_bytes()
            if (not key.strip() or hashlib.sha256(key).hexdigest() not in bootstrap
                    or not re.fullmatch("[0-9a-f]{64}", checksum) or checksum not in bootstrap
                    or f'BASE_URL="{url}"' not in bootstrap or not archive.stat().st_size):
                continue
        except (OSError, UnicodeError):
            continue
        candidates[agent_ref(token)] = url
    return candidates


def agent_release(rows, directory, master, default=None):
    candidates = agent_releases(rows, directory, master)
    if default is not None:
        if default not in candidates:
            raise ValueError("Выбранный токен недоступен. Выберите новый токен по умолчанию в разделе «Токены нод».")
        return candidates[default]
    if len(candidates) > 1:
        raise ValueError("Доступно несколько раздач. Выберите токен по умолчанию в разделе «Токены нод».")
    if not candidates:
        raise ValueError("Нет готовой раздачи мастера. Опубликуйте токен с SSH-ключом в разделе «Токены нод».")
    return next(iter(candidates.values()))


def publish_script(repo_dir: str) -> str:
    """Путь к publish.sh внутри клона монорепы на мастере."""
    return f"{(repo_dir or '').rstrip('/')}/appaz-vpn/deploy/master/publish.sh"


def publish_env(token: str, *, repo_dir: str, dir_base: str, url_base: str,
                enroll_ssh: bool, pull: bool = False, master_api_host: str = "") -> dict[str, str]:
    """env для вызова publish.sh по одному токену. Токен валидируется (иначе
    ValueError — чтобы кривой токен не улетел в путь/URL). PULL=0 по умолчанию
    (клон обновляется отдельно). PUBLISH_PUBKEY — из тумблера enroll_ssh.
    MASTER_API_HOST — СТАБИЛЬНЫЙ хост нода→мастер API (EDGE_MASTER_ADDR): bootstrap шлёт
    enroll/templates/notify на него, а не на host тарбола (BASE_URL). Пусто → host из BASE_URL.
    Чистим от схемы/слэша/пробелов (должен быть голый host)."""
    tok = (token or "").strip().lower()
    if not valid_token(tok):
        raise ValueError(f"bad token: {token!r}")
    mah = str(master_api_host or "").strip()
    mah = mah.split("://", 1)[-1].strip("/").strip()    # голый host (без схемы/слэша)
    return {
        "REPO_DIR": repo_dir,
        "PULL": "1" if pull else "0",
        "PUBLISH_DIR": publish_dir(dir_base, tok),
        "BASE_URL": publish_url(url_base, tok),
        "PUBLISH_PUBKEY": "1" if enroll_ssh else "0",
        "MASTER_API_HOST": mah,
    }


def merge_tokens(fs_tokens, db_rows) -> list[dict]:
    """Слить токены-КАТАЛОГИ (с FS) с метаданными БД (label/enroll_ssh). Возвращает
    по каждому ВАЛИДНОМУ fs-токену: {token, label, enroll_ssh}. db_rows — список
    dict/row с ключами token/label/enroll_ssh. Нет записи в БД → enroll_ssh=True
    (дефолт «подключать по SSH»), label=''. Сортировка по token для стабильности."""
    by_tok = {}
    for r in db_rows or []:
        t = str((r.get("token") if isinstance(r, dict) else r) or "").strip().lower()
        if t:
            by_tok[t] = r
    out = []
    for t in sorted({str(x).strip().lower() for x in (fs_tokens or [])}):
        if not valid_token(t):
            continue
        row = by_tok.get(t)
        out.append({
            "token": t,
            "label": (row.get("label") if row else "") or "",
            "enroll_ssh": bool(row.get("enroll_ssh")) if row else True,
            "has_password": bool(row.get("has_password")) if row else False,
            "base_url": (row.get("base_url") if row else "") or "",
        })
    return out


def oneliner(url_base: str, token: str) -> str:
    """Команда для НОВОЙ ноды (как печатает publish.sh). Токен валидируется."""
    tok = (token or "").strip().lower()
    if not valid_token(tok):
        raise ValueError(f"bad token: {token!r}")
    return f"curl -sSL {publish_url(url_base, tok)}/bootstrap.sh | bash"


# ───────────────────────── Async CRUD (метаданные токена) ────────────────────
async def list_db(conn) -> list[dict]:
    rows = await conn.fetch(
        "SELECT token, label, enroll_ssh, base_url, "
        "(password_hash IS NOT NULL) AS has_password "
        "FROM node_tokens")
    return [dict(r) for r in rows]


async def upsert(conn, token: str, *, label: str = "", enroll_ssh: bool = True,
                 base_url: str = "") -> None:
    tok = (token or "").strip().lower()
    if not valid_token(tok):
        raise ValueError(f"bad token: {token!r}")
    bu = str(base_url or "").strip()
    if not valid_base_url(bu):
        raise ValueError(f"bad base_url: {base_url!r}")
    await conn.execute(
        "INSERT INTO node_tokens (token, label, enroll_ssh, base_url) VALUES ($1,$2,$3,$4) "
        "ON CONFLICT (token) DO UPDATE SET label = EXCLUDED.label, "
        "enroll_ssh = EXCLUDED.enroll_ssh, base_url = EXCLUDED.base_url",
        tok, (label or "").strip()[:100] or None, bool(enroll_ssh), bu[:300] or None)


async def get_base_url(conn, token: str) -> str:
    """Пер-токен BASE_URL раздачи или '' (нет записи / глобальный)."""
    r = await conn.fetchval(
        "SELECT base_url FROM node_tokens WHERE token = $1",
        (token or "").strip().lower())
    return (r or "").strip()


async def get_enroll(conn, token: str) -> bool:
    """Тумблер enroll_ssh токена; нет записи → True (дефолт «подключать по SSH»)."""
    r = await conn.fetchval(
        "SELECT enroll_ssh FROM node_tokens WHERE token = $1",
        (token or "").strip().lower())
    return True if r is None else bool(r)


async def delete_token(conn, token: str) -> None:
    """Удалить метаданные токена + его pending email-подтверждения (FS-каталог раздачи
    удаляет вызывающий — это revoke bootstrap/реле)."""
    tok = (token or "").strip().lower()
    await conn.execute("DELETE FROM node_token_pw_confirms WHERE token = $1", tok)
    await conn.execute("DELETE FROM node_tokens WHERE token = $1", tok)


# ───────────────────────── Пароль токена (bcrypt-хеш) ────────────────────────
async def get_password_hash(conn, token: str) -> str | None:
    """bcrypt-хеш пароля токена или None (нет пароля / нет записи)."""
    return await conn.fetchval(
        "SELECT password_hash FROM node_tokens WHERE token = $1",
        (token or "").strip().lower())


async def has_password(conn, token: str) -> bool:
    return bool(await get_password_hash(conn, token))


async def set_password_hash(conn, token: str, password_hash: str | None) -> None:
    """Активировать/снять пароль токена. Строка автоматически создаётся (upsert),
    если токена ещё не было в метаданных. None → снять пароль. Два явных пути (без
    CASE/реюза `$2`) — чтобы asyncpg не спотыкался на выводе типа параметра."""
    tok = (token or "").strip().lower()
    if not valid_token(tok):
        raise ValueError(f"bad token: {token!r}")
    if password_hash is None:
        await conn.execute(
            "INSERT INTO node_tokens (token, password_hash, password_set_at) "
            "VALUES ($1, NULL, NULL) "
            "ON CONFLICT (token) DO UPDATE SET password_hash = NULL, password_set_at = NULL",
            tok)
    else:
        await conn.execute(
            "INSERT INTO node_tokens (token, password_hash, password_set_at) "
            "VALUES ($1, $2, NOW()) "
            "ON CONFLICT (token) DO UPDATE SET password_hash = EXCLUDED.password_hash, "
            "password_set_at = NOW()",
            tok, password_hash)


# ─────────────────── Email-подтверждения смены пароля (CRUD) ─────────────────
async def create_confirm(conn, confirm_id: str, token: str, kind: str,
                         new_hash: str | None, ttl_sec: int) -> None:
    await conn.execute(
        "INSERT INTO node_token_pw_confirms (id, token, kind, new_hash, expires_at) "
        "VALUES ($1, $2, $3, $4, NOW() + ($5 || ' seconds')::interval)",
        confirm_id, (token or "").strip().lower(), kind, new_hash, str(int(ttl_sec)))


async def get_confirm(conn, confirm_id: str) -> dict | None:
    """Строка подтверждения + `expires_epoch` (для чистой `confirm_usable`)."""
    r = await conn.fetchrow(
        "SELECT id, token, kind, new_hash, used_at, "
        "EXTRACT(EPOCH FROM expires_at) AS expires_epoch "
        "FROM node_token_pw_confirms WHERE id = $1", confirm_id or "")
    return dict(r) if r else None


async def mark_confirm_used(conn, confirm_id: str) -> None:
    await conn.execute(
        "UPDATE node_token_pw_confirms SET used_at = NOW() WHERE id = $1", confirm_id)


async def purge_expired_confirms(conn) -> None:
    """Удалить истёкшие/использованные ссылки (амортизированная чистка на запрос)."""
    await conn.execute(
        "DELETE FROM node_token_pw_confirms "
        "WHERE expires_at < NOW() OR used_at IS NOT NULL")
