"""Redis-based rate-limit с adaptive reputation (Sprint 2.A).

Заменяет ratelimit_inmem (in-memory fixed-window — заглушку Sprint 0).
Атомарный Lua token-bucket, shared между всеми воркерами sihaweb/sihaadmin.

Использование:
    from core import ratelimit

    result = await ratelimit.check("login_ip", subject=ip)
    if not result.allowed:
        return JSONResponse({"msg": f"Подождите {result.retry_after} сек."},
                            status_code=429)
    # ... auth логика ...
    if password_wrong:
        await ratelimit.penalty("login_ip", ip, severity="auth_fail")
    else:
        await ratelimit.reward("login_ip", ip)

Reputation:
  - 0..100 per subject (IP, email, user_id) — общий для всех правил субъекта
  - Decay per-subject через TTL (24h без активности → expire → reset на 100)
  - Adapts bucket capacity/refill:
      90..100  → full rate
      60..90   → 70%
      30..60   → 30%
       0..30   → 10% (фактически заблокирован)

Fail-mode:
  - 'open' (login, register, sub): Redis недоступен → allow + warn-log
  - 'closed' (admin_login, admin_2fa): Redis недоступен → deny с retry=60
"""

import logging
import time
from dataclasses import dataclass
from pathlib import Path

from redis.asyncio import Redis
from redis.asyncio.connection import BlockingConnectionPool

from core import config

from core.rate_limits import get_rule

log = logging.getLogger("ratelimit")

_pool: BlockingConnectionPool | None = None
_redis: Redis | None = None
_lua_sha: str | None = None

_LUA_SCRIPT = (Path(__file__).resolve().parent
               / "ratelimit_lua" / "token_bucket.lua").read_text()

# Reputation expires после 24h без активности — даёт «забыть» прошлые грехи
REPUTATION_TTL_SECONDS = 24 * 60 * 60


@dataclass
class RateLimitResult:
    """Результат check(): allowed + retry_after + диагностика для логов."""
    allowed: bool
    retry_after: int = 0
    reputation: int = 100
    effective_capacity: int = 0

    @property
    def reputation_tier(self) -> str:
        """Лейбл для метрики/логов: trusted | normal | suspicious | hostile."""
        if self.reputation >= 90:
            return "trusted"
        if self.reputation >= 60:
            return "normal"
        if self.reputation >= 30:
            return "suspicious"
        return "hostile"


async def _get_redis() -> Redis:
    """Lazy-init Redis pool. Lua-скрипт загружается один раз при первом доступе."""
    global _pool, _redis, _lua_sha
    if _redis is None:
        _pool = BlockingConnectionPool(
            host=config.REDIS_HOST,
            port=config.REDIS_PORT, password=config.REDIS_PASSWORD,
            db=config.REDIS_DB_RATELIMIT,
            max_connections=20,
            timeout=2,
            decode_responses=True,
            socket_timeout=2,
            socket_connect_timeout=2,
        )
        _redis = Redis(connection_pool=_pool)
        _lua_sha = await _redis.script_load(_LUA_SCRIPT)
        log.info("Rate-limit Redis ready (db=%d, lua sha=%s)",
                 config.REDIS_DB_RATELIMIT, _lua_sha[:8])
    return _redis


async def check(rule_name: str, subject: str) -> RateLimitResult:
    """Проверить лимит. Атомарно списывает токен из bucket'а если разрешено.

    Subject — стабильный идентификатор: IP, email, user_id и т.п.
    Возвращает RateLimitResult с allowed/retry_after/reputation.
    """
    rule = get_rule(rule_name)
    bucket_key = f"rl:b:{rule_name}:{subject}"
    rep_key = f"rl:r:{subject}"
    now_ms = int(time.time() * 1000)
    ttl = max(60, rule.window_sec * 2)

    try:
        redis = await _get_redis()
        # evalsha может отвалиться NOSCRIPT если Redis перезагружался — fallback на eval.
        try:
            res = await redis.evalsha(
                _lua_sha, 2, bucket_key, rep_key,
                rule.capacity, rule.refill_per_sec, now_ms,
                "1" if rule.reputation_sensitive else "0",
                ttl,
            )
        except Exception as e:
            if "NOSCRIPT" in str(e):
                res = await redis.eval(
                    _LUA_SCRIPT, 2, bucket_key, rep_key,
                    rule.capacity, rule.refill_per_sec, now_ms,
                    "1" if rule.reputation_sensitive else "0",
                    ttl,
                )
            else:
                raise

        allowed, retry_after, rep, eff_cap = res
        return RateLimitResult(
            allowed=bool(int(allowed)),
            retry_after=int(retry_after),
            reputation=int(rep),
            effective_capacity=int(eff_cap),
        )
    except Exception as e:
        # Tiered fail-mode
        if rule.fail_mode == "open":
            log.warning("Rate-limit Redis fail (%s/%s): %s — ПРОПУСКАЕМ (open)",
                        rule_name, subject, e)
            return RateLimitResult(allowed=True, reputation=100,
                                   effective_capacity=rule.capacity)
        else:
            log.error("Rate-limit Redis fail (%s/%s): %s — ОТКАЗ (closed)",
                      rule_name, subject, e)
            return RateLimitResult(allowed=False, retry_after=60,
                                   reputation=0, effective_capacity=0)


async def penalty(rule_name: str, subject: str, *,
                  severity: str = "block") -> None:
    """Уменьшить reputation. severity=
        'block'     — лимит сработал (penalty_on_block из правила)
        'auth_fail' — неверный пароль/код (penalty_on_auth_fail)
        'abuse'    — явный абуз (×2 от block)
    """
    rule = get_rule(rule_name)
    if severity == "block":
        points = rule.penalty_on_block
    elif severity == "auth_fail":
        points = rule.penalty_on_auth_fail
    elif severity == "abuse":
        points = rule.penalty_on_block * 2
    else:
        points = 10

    rep_key = f"rl:r:{subject}"
    try:
        redis = await _get_redis()
        current = int(await redis.get(rep_key) or 100)
        new = max(0, current - points)
        if new != current:
            await redis.setex(rep_key, REPUTATION_TTL_SECONDS, new)
            log.info("penalty(%s/%s, %s): reputation %d → %d",
                     rule_name, subject, severity, current, new)
    except Exception as e:
        # Penalty это «best effort», не валим запрос если Redis лежит.
        log.warning("penalty redis fail: %s", e)


async def reward(rule_name: str, subject: str) -> None:
    """Успешное действие — чистим bucket (юзер не «висит» на лимите после
    легитимного входа) и повышаем reputation."""
    rule = get_rule(rule_name)
    bucket_key = f"rl:b:{rule_name}:{subject}"
    rep_key = f"rl:r:{subject}"
    try:
        redis = await _get_redis()
        await redis.delete(bucket_key)
        if rule.reward_on_success > 0:
            current = int(await redis.get(rep_key) or 100)
            new = min(100, current + rule.reward_on_success)
            if new != current:
                await redis.setex(rep_key, REPUTATION_TTL_SECONDS, new)
                log.debug("reward(%s/%s): reputation %d → %d",
                          rule_name, subject, current, new)
    except Exception as e:
        log.warning("reward redis fail: %s", e)


async def get_reputation(subject: str) -> int:
    """Текущая reputation субъекта (для UI/debug). 100 если не было активности."""
    try:
        redis = await _get_redis()
        val = await redis.get(f"rl:r:{subject}")
        return int(val) if val else 100
    except Exception:
        return 100
