"""Чистая логика кнопок карточки подписки (ссылки сайт / бот / бот-поддержки).

Какие ссылки показать в карточке подписки VPN-клиента решается по ТРЁМ входам:
  • способы входа юзера: есть ли TG, есть ли почта (`has_tg`/`has_email`);
  • число «слотов» ссылок приложения (apps.json → `link_slots`, 1..3);
  • тип клиента (какие HTTP-заголовки /sub он реально читает).

Правило выбора РОЛЕЙ (роль ∈ {site, bot, support}):
  НАБОР = [site, bot, support] усечённый до `slots` (1=[site], 2=[site,bot],
  3=[site,bot,support]) — показываем столько ссылок, сколько приложение держит.
  ЕДИНСТВЕННОЕ исключение: `slots == 1` И только TG (нет почты) → [bot]
  (один слот — ведём TG-юзера прямо в бот, сайт ему без почты бесполезен).
Примеры:
  • v2raytun (slots=1): только TG → [bot]; почта / почта+TG → [site];
  • HAPP (slots=2): ВСЕГДА [site, bot] (любой набор способов входа);
  • INCY (slots=3): ВСЕГДА [site, bot, support].

Физические заголовки /sub и как клиенты их читают:
  • `profile-web-page-url` → кнопка «Сайт» (web_page);
  • `announce-url`         → у форков INCY/HAPP отдельная кнопка «Канал/Бот»;
    у vanilla (generic / v2raytun) — ЕДИНСТВЕННАЯ ссылка (только её и читает);
  • `support-url`          → кнопка «Поддержка» (форки; v2raytun игнорит).
Поэтому роли раскладываются по заголовкам ПО ТИПУ КЛИЕНТА:
  • форки (incy/happ) читают все три → site→web_page, bot→announce, support→support;
  • generic (v2raytun и пр.) читает только announce → roles[0] кладём в announce,
    web_page/support пустые.

Пустая строка ('') в результате = заголовок НЕ отдавать (кнопка скрыта).
Регулируется БЕЗ хардкода: `slots` приходит из apps.json (link_slots), остальное —
это правило. Тест=бой: и /sub, и тест зовут ровно эти функции.
"""
from __future__ import annotations

ROLE_SITE = "site"
ROLE_BOT = "bot"
ROLE_SUPPORT = "support"

_FORKS = ("incy", "happ")


def choose_sub_roles(has_tg: bool, has_email: bool, slots: int) -> list[str]:
    """Упорядоченный список ролей ссылок для карточки подписки (см. модуль-докстринг)."""
    try:
        slots = max(1, min(3, int(slots)))
    except (TypeError, ValueError):
        slots = 1
    # 1 слот + только TG (нет почты) → ведём прямо в бот (единственное исключение).
    if slots == 1 and has_tg and not has_email:
        return [ROLE_BOT]
    # Иначе — приоритетный набор, усечённый до числа слотов.
    return [ROLE_SITE, ROLE_BOT, ROLE_SUPPORT][:slots]


def sub_button_headers(client_kind: str, roles: list[str], *,
                       site_url: str, bot_url: str, support_url: str) -> dict:
    """Разложить роли по физическим заголовкам /sub ПО ТИПУ КЛИЕНТА.
    Возвращает {'web_page','announce','support'}; '' = заголовок не отдаём."""
    url_for = {ROLE_SITE: site_url or "", ROLE_BOT: bot_url or "",
               ROLE_SUPPORT: support_url or ""}
    out = {"web_page": "", "announce": "", "support": ""}
    if client_kind in _FORKS:
        slot_of = {ROLE_SITE: "web_page", ROLE_BOT: "announce", ROLE_SUPPORT: "support"}
        for r in roles:
            slot = slot_of.get(r)
            if slot and not out[slot]:
                out[slot] = url_for.get(r, "")
    else:
        # generic (v2raytun и пр.): читает только announce-url → первая роль туда.
        if roles:
            out["announce"] = url_for.get(roles[0], "")
    return out


def sub_button_urls(client_kind: str, has_tg: bool, has_email: bool, slots: int, *,
                    site_url: str, bot_url: str, support_url: str) -> dict:
    """Итог: роли (choose_sub_roles) → заголовки (sub_button_headers). Чистая."""
    roles = choose_sub_roles(has_tg, has_email, slots)
    return sub_button_headers(client_kind, roles, site_url=site_url,
                              bot_url=bot_url, support_url=support_url)
