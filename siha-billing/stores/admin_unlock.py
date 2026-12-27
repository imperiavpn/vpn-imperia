"""admin_unlock.py — Telegram-разблокировка IP для входа в админку.

Файрвол `/admin` (nginx geo-tier, tier 0 → 444) НЕ снимаем — админка остаётся
невидимой для чужих. Вместо этого владелец из любого места шлёт `/unlock` VPN-боту
→ одноразовая ссылка → открывает её С НУЖНОГО устройства → `GET /unlock/<token>`
(публичный, на sihaweb) ловит РЕАЛЬНЫЙ IP и временно добавляет его в geo-include
whitelist (tier). Для НЕразблокированных IP /admin по-прежнему недоступен.

Источник истины по IP — сам include-файл (`ADMIN_UNLOCK_CONF_PATH`), с inline-TTL в
комментарии `# exp=<unixts>`: любой пере-рендер роняет протухшие (unlock/lock/sweep).
Одноразовый токен ссылки — в Redis (короткий TTL, GETDEL). Чистые `build_allow_inc`/
`parse_allow_inc`/`tg_allowed` — тест=бой; запись файла + `nginx -t` + reload — как
`master_realip` (бэкенд на МАСТЕРЕ, не бросает — результат в полях).

⚠️ Access-control (кому можно, какой tier) — ТОЛЬКО из `.env` (`ADMIN_UNLOCK_*`), не
из админки/business_settings: иначе скомпрометированная админ-сессия разблокирует себя.
"""
from __future__ import annotations

import asyncio
import logging
import os
import secrets
import time

from core import config
from core.redis_store import get_redis
from stores.edge_domains import valid_ip

log = logging.getLogger(__name__)

_HEADER = (
    "# AUTO-GENERATED SihaVPN — динамически разблокированные IP для входа в админку\n"
    "# (Telegram /unlock). Включается в geo $sihavpn_access_tier на мастере. РУКАМИ НЕ\n"
    "# ПРАВИТЬ (перезатрётся). Пусто (нет строк) = нет разблокировок.\n"
)
_TOK_PREFIX = "admin_unlock:tok:"


# ───────────────────────── Чистые (тест=бой) ────────────────────────────────
def parse_tg_ids(csv: str) -> set[int]:
    """CSV TG user id → множество int (разделители `, ; пробел`)."""
    out: set[int] = set()
    for p in (csv or "").replace(";", ",").replace(" ", ",").split(","):
        p = p.strip()
        if p and p.lstrip("-").isdigit():
            out.add(int(p))
    return out


def tg_allowed(tg_id, csv: str) -> bool:
    """Разрешён ли этому TG id `/unlock`. Пустой список → никому (False)."""
    try:
        return int(tg_id) in parse_tg_ids(csv)
    except (TypeError, ValueError):
        return False


def clamp_tier(tier) -> int:
    """tier разблокировки: только 1 (подсеть-уровень, +email-код) или 2 (full trust)."""
    try:
        t = int(tier)
    except (TypeError, ValueError):
        return 2
    return 2 if t >= 2 else 1


def parse_allow_inc(text: str) -> list[dict]:
    """Распарсить include-файл → [{ip, tier, exp}]. Терпим к мусору/руке."""
    out: list[dict] = []
    for line in (text or "").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        body, _, comment = s.partition("#")
        body = body.strip().rstrip(";").strip()      # "<ip>/32 <tier>"
        parts = body.split()
        if len(parts) != 2:
            continue
        ip = parts[0].split("/", 1)[0]
        if not valid_ip(ip):
            continue
        exp = 0
        for tok in comment.split():
            if tok.startswith("exp="):
                try:
                    exp = int(tok[4:])
                except ValueError:
                    exp = 0
        out.append({"ip": ip, "tier": clamp_tier(parts[1]), "exp": exp})
    return out


def build_allow_inc(entries, now: float) -> str:
    """Собрать include-файл из НЕпротухших записей (exp>now). Дедуп по ip (последняя
    побеждает), порядок — по возрастанию exp. Чистая (тест=бой)."""
    live: dict[str, dict] = {}
    for e in entries:
        ip = str(e.get("ip") or "").strip()
        exp = int(e.get("exp") or 0)
        if ip and valid_ip(ip) and exp > now:
            live[ip] = {"tier": clamp_tier(e.get("tier")), "exp": exp}
    out = [_HEADER]
    for ip, v in sorted(live.items(), key=lambda kv: kv[1]["exp"]):
        out.append(f"{ip}/32 {v['tier']};  # exp={v['exp']}")
    return "\n".join(out) + "\n"


def upsert_entry(entries, ip: str, tier, exp) -> list[dict]:
    """Добавить/заменить запись по ip (чистая → новый список)."""
    out = [e for e in entries if e.get("ip") != ip]
    out.append({"ip": ip, "tier": clamp_tier(tier), "exp": int(exp)})
    return out


# ───────────────────────── Запись на мастере (не бросает) ───────────────────
async def _run(*argv: str, timeout: int = 20) -> tuple[int, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    except Exception as e:  # noqa: BLE001
        return 127, f"{type(e).__name__}: {e}"
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        return 124, f"таймаут ({timeout}с): {' '.join(argv)}"
    return (proc.returncode if proc.returncode is not None else -1), \
           (out or b"").decode("utf-8", "replace")[-2000:]


def _read_conf() -> str:
    try:
        with open(config.ADMIN_UNLOCK_CONF_PATH, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return ""
    except Exception as e:  # noqa: BLE001
        log.warning("admin_unlock read %s: %s", config.ADMIN_UNLOCK_CONF_PATH, e)
        return ""


async def _write_and_reload(conf: str) -> dict:
    """Атомарно записать include + `nginx -t` + reload. Провал -t → ОТКАТ. Идемпотентно."""
    path = config.ADMIN_UNLOCK_CONF_PATH
    current = _read_conf()
    if current.strip() == conf.strip():
        return {"ok": True, "changed": False}
    try:
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(conf)
        os.replace(tmp, path)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "msg": f"не записать {path}: {type(e).__name__}: {e}"}
    rc, out = await _run("nginx", "-t")
    if rc != 0:
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(current or _HEADER)
        except Exception as e:  # noqa: BLE001
            log.warning("admin_unlock rollback %s: %s", path, e)
        log.warning("admin_unlock nginx -t fail: %s", out)
        return {"ok": False, "changed": False, "msg": f"nginx -t провал — откат. {out.strip()[-300:]}"}
    rc2, out2 = await _run("systemctl", "reload", "nginx")
    if rc2 != 0:
        log.warning("admin_unlock reload fail: %s", out2)
    return {"ok": rc2 == 0, "changed": True}


async def add_ip(ip: str) -> dict:
    """Разблокировать IP на `ADMIN_UNLOCK_TTL_HOURS` ч (tier `ADMIN_UNLOCK_TIER`)."""
    if not valid_ip(ip):
        return {"ok": False, "msg": "неверный IP"}
    now = time.time()
    exp = int(now + max(1, config.ADMIN_UNLOCK_TTL_HOURS) * 3600)
    entries = upsert_entry(parse_allow_inc(_read_conf()), ip, config.ADMIN_UNLOCK_TIER, exp)
    r = await _write_and_reload(build_allow_inc(entries, now))
    return {**r, "ip": ip, "exp": exp, "tier": clamp_tier(config.ADMIN_UNLOCK_TIER),
            "ttl_hours": max(1, config.ADMIN_UNLOCK_TTL_HOURS)}


async def clear_all() -> dict:
    """Снять ВСЕ разблокировки сразу (/lock)."""
    return await _write_and_reload(build_allow_inc([], time.time()))


async def sweep() -> dict:
    """Пере-рендерить файл (роняет протухшие). Для периодического прогона."""
    return await _write_and_reload(build_allow_inc(parse_allow_inc(_read_conf()), time.time()))


# ───────────────────────── Одноразовый токен ссылки (Redis) ─────────────────
async def issue_token(tg_id: int) -> str:
    token = secrets.token_urlsafe(24)
    r = await get_redis()
    await r.set(_TOK_PREFIX + token, str(int(tg_id)),
                ex=max(60, config.ADMIN_UNLOCK_TOKEN_TTL_MIN * 60))
    return token


def valid_token_shape(token: str) -> bool:
    """Форма токена (token_urlsafe → [A-Za-z0-9_-]). Защита до похода в Redis."""
    t = token or ""
    return bool(t) and len(t) <= 128 and all(c.isalnum() or c in "-_" for c in t)


async def consume_token(token: str) -> int | None:
    """Одноразово разменять токен → tg_id (или None). GETDEL (fallback get+del)."""
    if not valid_token_shape(token):
        return None
    r = await get_redis()
    key = _TOK_PREFIX + token
    try:
        val = await r.getdel(key)
    except Exception:  # noqa: BLE001 — старый redis без GETDEL
        val = await r.get(key)
        if val is not None:
            await r.delete(key)
    if val is None:
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None
