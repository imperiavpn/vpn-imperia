"""Read-only public pages for VPN Imperia. No identity, order or payment writes."""
from html import escape
import json
from pathlib import Path
from string import Template

import asyncpg
from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, HTMLResponse

from core import imperia
from core.subscriptions import Tier
from stores import landing_store, subscriptions

router = APIRouter()
ROOT = Path(__file__).resolve().parents[1] / "frontend/public"
TEMPLATES = {name: Template((ROOT / f"{name}.html").read_text(encoding="utf-8"))
             for name in ("shell", "hero", "pricing", "login", "cabinet")}
ASSETS = {"account.js": "text/javascript", "customer.js": "text/javascript", "cabinet.css": "text/css", "cabinet.js": "text/javascript",
          "login.css": "text/css", "login.js": "text/javascript",
          "imperial.css": "text/css", "public.css": "text/css", "public.js": "text/javascript",
          "crown.svg": "image/svg+xml", "seal.svg": "image/svg+xml"}
SECTIONS = {"benefits": "Преимущества", "pricing": "Тарифы", "instructions": "Инструкции", "faq": "FAQ"}
LEGAL = {"terms": "Пользовательское соглашение", "privacy": "Политика конфиденциальности"}
PAGES = {"": "Один VPN для всех ваших устройств", **SECTIONS, **LEGAL, "login": "Войти в кабинет",
         "cabinet": "Личный кабинет", "mini": "Личный кабинет"}
FILES = {"/assets/" + name: mime for name, mime in ASSETS.items()}
FILES["/humans.txt"] = "text/plain"
PUBLIC_PATHS = {"/" + name for name in PAGES} | FILES.keys()

# Illustrations from the signed-off PDF. Non-numeric IDs cannot be sent as tariff IDs.
EXAMPLES = (
    dict(id="demo-30", name="1 месяц", duration_days=30, tiers=(Tier(2, 30000),)),
    dict(id="demo-90", name="3 месяца", duration_days=90, tiers=(Tier(2, 90000), Tier(5, 180000))),
)
EXAMPLE_NOTE = '<small class="example">Стоимость показана для примера</small>'
ICONS = {
    "arrow": "M4 12h16m-7-7 7 7-7 7",
    "chevron": "m9 6 6 6-6 6",
    "shield": "M12 2 3 5l1 10 8 7 8-7 1-10ZM8 12l3 3 5-6",
    "link": "m10 13 4-4M7 11l-2 2a4.25 4.25 0 0 0 6 6l3-3m3-3 2-2a4.25 4.25 0 0 0-6-6l-3 3",
    "globe": "M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0ZM2 12h20M12 2c-6 5-6 15 0 20 6-5 6-15 0-20Z",
    "devices": "M10 17H2V4h18v4M1 20h9m4-9h8v11h-8zM17 19h2",
    "check": "m5 12 4 4L19 6",
}
DOCUMENTS = {
    "terms": (
        ("Доступ к сервису", "Подписка предусматривает единый срок доступа и лимит устройств. Эти параметры и общая стоимость показываются при выборе тарифа."),
        ("Продление и смена тарифа", "Продление добавляет дни к текущему сроку. Увеличение лимита оплачивается за оставшуюся часть периода. Уменьшение действует со следующего периода."),
        ("Ссылка подписки", "Храните ссылку в тайне. Если она попала к другому человеку, пересоздайте её и проверьте список устройств."),
        ("Перед публикацией", "Предстоит указать исполнителя, порядок оплаты, возвратов и отмены, ответственность сторон и способ обращения в поддержку."),
    ),
    "privacy": (
        ("Публичные страницы", "Для сравнения тарифов не требуется регистрация. Ссылка на выбранный тариф содержит только идентификатор варианта и число устройств."),
        ("Аккаунт и подписка", "Для входа предусмотрены Telegram ID или подтверждённая электронная почта. Для учёта устройств сервис использует хеш идентификатора устройства в пределах подписки."),
        ("Розыгрыши и поддержка", "Номер телефона для участия в эфире вводится отдельно. Обращения и вложения хранятся в истории поддержки."),
        ("Перед публикацией", "Предстоит указать оператора данных, цели и основания обработки, сроки хранения, получателей и контакты для запросов."),
    ),
}


def icon(key):
    return (f'<svg class="icon {key}" viewBox="0 0 24 24" width="22" height="22" fill="none" '
            f'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" '
            f'aria-hidden="true"><path d="{ICONS[key]}"/></svg>')


def quantity(number, forms):
    last = number % 10
    index = 2 if 11 <= number % 100 <= 14 else 0 if last == 1 else 1 if 2 <= last <= 4 else 2
    return f"{number} {forms[index]}"


def money(kopecks):
    rub, kop = divmod(kopecks, 100)
    return f"{rub:,}".replace(",", " ") + (f",{kop:02}" if kop else "") + " ₽"


def text(obj, key, fallback=""):
    value = obj.get(key)
    return escape(value.strip()) if isinstance(value, str) and value.strip() else fallback


def block(cfg, name):
    return cfg[name] if isinstance(cfg.get(name), dict) else {}


def items(section):
    rows = section.get("items")
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def selector(catalogue, query):
    """Render the complete price matrix in HTML. JS only switches between server-calculated labels."""
    plans = catalogue or EXAMPLES
    default = plans[0] if catalogue else plans[-1]
    selected = next((p for p in plans if str(p["id"]) == query.get("tariff")), default)
    valid_pair = any(query.get("devices") == str(t.device_limit) for t in selected["tiers"])
    outdated = (query.get("tariff", str(selected["id"])) != str(selected["id"])
                or ("devices" in query and not valid_pair))
    notice = ('<p class="draft" role="status">Вариант по ссылке недоступен. Проверьте срок и число устройств.</p>'
              if outdated else "")
    periods, groups, fallback = [], [], []
    for plan in plans:
        active = plan is selected
        name = escape(plan["name"])
        days = quantity(plan["duration_days"], ("день", "дня", "дней"))
        description = text(plan, "description")
        key = str(plan["id"])
        checked = " checked" if active else ""
        periods.append(
            f'<label class="period"><input type="radio" name="tariff" value="{key}"{checked}>'
            f'<span><strong>{name}</strong><small>{days}</small>{icon("check")}</span></label>'
        )
        choices = []
        prices = []
        tiers = plan["tiers"]
        chosen = next((t for t in tiers if str(t.device_limit) == query.get("devices")), tiers[0])
        for tier in tiers:
            limit = tier.device_limit
            devices = quantity(limit, ("устройство", "устройства", "устройств"))
            total = money(tier.total_kopecks)
            checked = " checked" if tier is chosen else ""
            choices.append(
                f'<label class="tier"><input type="radio" name="devices-{key}" value="{limit}" '
                f'data-price="{total}" data-devices="{devices}"{checked}>'
                f'<span>{devices}</span></label>'
            )
            prices.append(f"{limit} устр. — {total}")
            if active and tier is chosen:
                state = dict(name=name, days=days, limit=limit, total=total, description=description,
                             duration=f"За {days}", choice=f"{name} · {devices}",
                             caption=f"{days} доступа за {total}")
        fixed = '<p class="fixed">Количество устройств фиксировано</p>' if len(tiers) == 1 else ""
        groups.append(
            f'<fieldset data-group="{key}" data-name="{name}" data-days="{days}" data-description="{description}"'
            f'{"" if active else " hidden disabled"}><legend>Количество устройств</legend>'
            f'<div class="options">{"".join(choices)}</div>{fixed}</fieldset>'
        )
        fallback.append(f'<p>{name}</p><p>{plan["duration_days"]} дн. · {" / ".join(prices)}</p>')
    example = "" if catalogue else EXAMPLE_NOTE
    calculator = TEMPLATES["pricing"].substitute(
        **state, shield=icon("shield"), demo=str(not catalogue).lower(), example=example,
        periods="".join(periods), tiers="".join(groups), price_list="".join(fallback), arrow=icon("arrow"),
    )
    return notice + calculator, dict(choice=state["choice"], caption=state["caption"], example=example)


def section(key, title, body, standalone):
    heading = "h1" if standalone else "h2"
    return (f'<section class="section" id="{key}" aria-labelledby="{key}-heading"><div class="wrap">'
            f'<{heading} id="{key}-heading">{title}</{heading}>{body}</div></section>')


def benefits(data):
    symbols = ("link", "globe", "devices")
    return '<ul class="benefits">' + "".join(
        f'<li>{icon(symbols[i % len(symbols)])}<h3>{text(row, "title")}</h3><p>{text(row, "text")}</p></li>'
        for i, row in enumerate(items(data))
    ) + "</ul>"


def instructions(data):
    steps = "".join(f'<li><h3>{text(row, "title")}</h3><p>{text(row, "text")}</p></li>'
                    for row in items(data))
    return f'<div class="guide"><ol>{steps}</ol>' + """
    <aside class="panel">
      <span class="overline">Приложения</span>
      <h3>Импорт из буфера обмена</h3>
      <p>Откройте один из клиентов после копирования ссылки.</p>
      <details open name="client"><summary>Happ</summary>
        <p>Нажмите «+» и выберите добавление из буфера обмена. Откройте добавленный профиль.</p></details>
      <details name="client"><summary>INCY</summary>
        <p>Откройте список подписок, добавьте новую и вставьте скопированную ссылку.</p></details>
      <details name="client"><summary>v2rayTun</summary>
        <p>Нажмите «+», выберите импорт из буфера обмена и обновите список серверов.</p></details>
      <small>Названия пунктов могут отличаться в вашей версии приложения.</small>
    </aside></div>"""


def render(view, catalogue, query, cfg):
    home = not view

    def link(key):
        return f"#{key}" if home or view == key else f"/{key}"

    current = ' aria-current="page"'
    nav = "".join(f'<a href="{link(key)}"{current if view == key else ""}>{name}</a>'
                  for key, name in SECTIONS.items())
    content = []
    if view in {"cabinet", "mini"}:
        nav = ('<a href="#overview">Подписка</a><a href="#slots">Устройства</a>'
               '<a href="/instructions">Помощь</a><a href="/login?settings">Профиль</a>')
        content.append(TEMPLATES["cabinet"].substitute(
            arrow=icon("arrow"), devices=icon("devices"), shield=icon("shield"), chevron=icon("chevron"),
            waves="".join(f'<use href="#wave" transform="translate(0 {i*2})"/>' for i in range(24)),
        ))
    elif view == "login":
        content.append(TEMPLATES["login"].substitute(arrow=icon("arrow")))
    elif view in LEGAL:
        body = '<p class="draft">Проект документа. Условия ещё не утверждены.</p>'
        rows=items(block(cfg,view)) or [dict(title=h,text=t) for h,t in DOCUMENTS[view]]
        body += "".join(f'<h2>{text(row,"title")}</h2><p>{text(row,"text")}</p>' for row in rows)
        content.append(section(view, text(block(cfg,view),"title",LEGAL[view]), f'<article>{body}</article>', True))
    else:
        if home or view == "pricing":
            calculator, state = selector(catalogue, query)
        hero = block(cfg, "hero")
        if home:
            content.append(TEMPLATES["hero"].substitute(
                **state, line1=text(hero, "title_line1", "VPN Imperia"), line2=text(hero, "title_line2"),
                buy_button=text(hero,"buy_button","Выбрать тариф"),login_button=text(hero,"login_button","Войти в кабинет"),
                guide_button=text(hero,"guide_button","Как подключиться?"),
                subtitle=text(hero, "subtitle"), arrow=icon("arrow"), shield=icon("shield"), chevron=icon("chevron"),
            ))
        sections = {"benefits": "features", "pricing": "pricing", "instructions": "steps", "faq": "faq"}
        for key, source in sections.items():
            if not home and key != view:
                continue
            data = block(cfg, source)
            if key == "benefits":
                body = benefits(data)
            elif key == "pricing":
                body = '<p class="subheading">' + text(data,"subtitle","Итоговая цена за весь срок.") + "</p>" + calculator
            elif key == "instructions":
                body = instructions(data)
            else:
                body = '<div class="faq">' + "".join(
                    f'<details><summary>{text(row, "question")}</summary><p>{text(row, "answer")}</p></details>'
                    for row in items(data)
                ) + "</div>"
            content.append(section(key, text(data, "title", SECTIONS[key]), body, not home))
    canonical = f"{imperia.SITE}/{view}"
    return TEMPLATES["shell"].substitute(
        view=view or "home", title=f"{PAGES[view]} | VPN Imperia", description=PAGES[view] + " · VPN Imperia",
        canonical=canonical, navigation=nav, content="".join(content), arrow=icon("arrow"),
        pricing=link("pricing"), instructions=link("instructions"),
        schema=json.dumps({"@context": "https://schema.org", "@type": "WebSite", "name": "VPN Imperia",
                           "alternateName": "Imperia VPN", "url": imperia.SITE + "/"}),
    )


async def public_page(request: Request):
    view = request.url.path[1:]
    catalogue = []
    if view in {"", "pricing"}:
        try:
            async with request.app.state.db.acquire() as conn:
                catalogue = await subscriptions.catalogue(conn)
        except (asyncpg.PostgresError, OSError, TimeoutError):
            return HTMLResponse("Каталог временно недоступен. Обновите страницу через минуту.",
                                status_code=503, headers={"Retry-After": "60"})
    cfg = landing_store.load()
    return HTMLResponse(render(view, catalogue, request.query_params, cfg),
                        headers={"Cache-Control": "no-store"})


async def public_file(request: Request):
    name = request.url.path.rsplit("/", 1)[-1]
    return FileResponse(ROOT / name, media_type=FILES[request.url.path], headers={"Cache-Control": "no-cache"})


for path in sorted(PUBLIC_PATHS):
    handler = public_file if path in FILES else public_page
    router.add_api_route(path, handler, methods=["GET", "HEAD"], include_in_schema=False)
