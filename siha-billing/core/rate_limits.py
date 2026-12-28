"""Конфигурация правил rate-limit (Sprint 2.A).

Каждое правило описывает:
  - capacity: максимум одновременных запросов в bucket'е (burst)
  - refill_per_sec: скорость восстановления токенов
  - reputation_sensitive: должна ли адаптация по reputation работать
  - fail_mode: 'open' (Redis down → пропускаем + warn) | 'closed' (Redis down → 503)
  - penalty_on_block: на сколько падает reputation при срабатывании лимита

Соотношение «лимит / окно» из старого ratelimit_inmem конвертируется так:
    limit=N, window_sec=W  →  capacity=N, refill_per_sec=N/W

Это даёт примерно то же поведение в стационарном режиме, плюс burst capacity.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Rule:
    name: str
    capacity: int
    refill_per_sec: float
    fail_mode: str = "open"            # 'open' | 'closed'
    reputation_sensitive: bool = True
    penalty_on_block: int = 10         # reputation -= N когда rate-limit отбил
    penalty_on_auth_fail: int = 5      # reputation -= N когда логин/код неверный
    reward_on_success: int = 2         # reputation += N при успехе

    @property
    def window_sec(self) -> int:
        """Эффективное окно — сколько секунд понадобится чтобы наполнить пустой
        bucket до capacity. Для UI / retry-after подсказки."""
        return int(self.capacity / self.refill_per_sec) if self.refill_per_sec > 0 else 3600


# ─────────── Правила ───────────
# Подбирались исходя из старых лимитов в ratelimit_inmem + reasonable burst:

RULES: dict[str, Rule] = {
    "mail_address": Rule("mail_address", capacity=4, refill_per_sec=4 / 3600, fail_mode="closed"),
    # /admin/login — 5 попыток / 15 мин. CLOSED: при недоступном Redis блокируем
    # (админка важнее, чем UX задержки), reputation не trim'им — админ
    # с одного-двух IP, ему нельзя «душить».
    "admin_login": Rule(
        name="admin_login",
        capacity=5, refill_per_sec=5.0 / 900,   # 1 токен каждые ~3 минуты
        fail_mode="closed", reputation_sensitive=False,
        penalty_on_block=20, penalty_on_auth_fail=15,
    ),

    # /admin/verify-code (Sprint 1.D.4) — 10 / 15 мин, тоже CLOSED.
    "admin_2fa": Rule(
        name="admin_2fa",
        capacity=10, refill_per_sec=10.0 / 900,
        fail_mode="closed", reputation_sensitive=False,
        penalty_on_block=15,
    ),

    # /api/auth/register по IP — 3 / час. OPEN: при падении Redis регистрация
    # не блокируется (плохой UX перевесит абуз ботнетом за минуты-часы).
    "register_ip": Rule(
        name="register_ip",
        capacity=3, refill_per_sec=3.0 / 3600,
        fail_mode="open", reputation_sensitive=True,
    ),

    # /api/auth/verify по IP — 20 / 15 мин. Подбор кода защищён ещё
    # email_verify_attempts в БД (Sprint 0.3), здесь — RL по IP.
    "verify_ip": Rule(
        name="verify_ip",
        capacity=20, refill_per_sec=20.0 / 900,
        fail_mode="open", reputation_sensitive=True,
    ),

    # /api/auth/login по IP — 10 / час.
    "login_ip": Rule(
        name="login_ip",
        capacity=10, refill_per_sec=10.0 / 3600,
        fail_mode="open", reputation_sensitive=True,
    ),

    # /api/auth/login по email — 5 / час (более жёсткий т.к. компрометация
    # конкретного email опаснее чем общая нагрузка).
    "login_email": Rule(
        name="login_email",
        capacity=5, refill_per_sec=5.0 / 3600,
        fail_mode="open", reputation_sensitive=True,
        penalty_on_block=15, penalty_on_auth_fail=10,
    ),

    # /sub/{device_id} — высокотраффичный endpoint. 60 / мин per-IP.
    # Sprint 3.C добавит ещё IP-tracking, здесь — базовый щит.
    "sub_ip": Rule(
        name="sub_ip",
        capacity=60, refill_per_sec=1.0,   # 60/min = 1/sec
        fail_mode="open", reputation_sensitive=True,
        penalty_on_block=5,                # не строжимся — много легитимного трафика
    ),

    # П.13: /api/promo/activate — 5 попыток / мин per-IP. Основной кулдаун
    # (6h) идёт по user_id через promo_store; здесь короткий IP-щит от
    # brute-force сканирования 5-символьного namespace (32^5 = 33M).
    "promo_ip": Rule(
        name="promo_ip",
        capacity=5, refill_per_sec=5.0 / 60,
        fail_mode="open", reputation_sensitive=True,
        penalty_on_block=15,               # серьёзное наказание — сканирование ≠ ошибка
    ),

    # Поддержка (sihasupport): сообщения клиента боту — 20 / мин на tg-юзера.
    # OPEN: при падении Redis поддержку не рубим (UX важнее абуза), penalty мягкий.
    # Косвенно бьёт и по частоте постинга в форум (1 пост на допущенное сообщение).
    "support_tg_msg": Rule(
        name="support_tg_msg",
        capacity=20, refill_per_sec=20.0 / 60,
        fail_mode="open", reputation_sensitive=True,
        penalty_on_block=5,
    ),

    # Поддержка, веб-livechat (Ф2): сообщения клиента из виджета — 20 / мин на
    # subject (web_session анонима ИЛИ user_id залогиненного). Как support_tg_msg:
    # OPEN (Redis down → не рубим поддержку), мягкий penalty.
    "support_web_msg": Rule(
        name="support_web_msg",
        capacity=20, refill_per_sec=20.0 / 60,
        fail_mode="open", reputation_sensitive=True,
        penalty_on_block=5,
    ),

    # Поддержка, открытие веб-тикета анонимом по IP — строго 3 / час (как
    # register_ip): не даём ботнету плодить топики в форуме. Turnstile стоит
    # ПЕРЕД этим, но IP-щит — второй эшелон на случай решённой капчи.
    "support_web_open_ip": Rule(
        name="support_web_open_ip",
        capacity=3, refill_per_sec=3.0 / 3600,
        fail_mode="open", reputation_sensitive=True,
        penalty_on_block=15,
    ),

    # Поддержка, веб-аплоад файлов — 10 / мин на subject (web_session/user_id).
    # Строже текстовых сообщений: аплоад тяжелее (до 20МБ видео через Redis-реле
    # + getFile при показе). OPEN (Redis down → не рубим), penalty как у msg.
    "support_web_upload": Rule(
        name="support_web_upload",
        capacity=10, refill_per_sec=10.0 / 60,
        fail_mode="open", reputation_sensitive=True,
        penalty_on_block=5,
    ),
}


def get_rule(name: str) -> Rule:
    """Возвращает правило по имени. Падает с понятной ошибкой если правила нет."""
    if name not in RULES:
        raise KeyError(
            f"Unknown rate-limit rule {name!r}. "
            f"Известные: {sorted(RULES.keys())}. "
            f"Зарегистрируйте в rate_limits.RULES."
        )
    return RULES[name]
