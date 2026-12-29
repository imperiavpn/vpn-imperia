"""Бренд проекта на сайте: знак «щит SV» (фавикон и иконки) и анимированный лого
«проекта SECURE».

Картинки — исходники владельца как есть (только снят фон → прозрачные), лежат в
`frontend/files/brand/`. Отдаёт их sihaweb по `/api/brand/<имя>`: префикс `/api/`
проксируют и edge-домены ЛК (serve_lk: `/auth/`, `/cabinet`, `/api/` —
`stores/edge_proxy`), поэтому лого и фавикон видны и при входе через них (корневой
`/favicon.ico` на edge не проксируется). Ссылки несут `?v=<хеш файла>` → браузер
кэширует навсегда (immutable), замена файла меняет хеш.

Лого — слои ОДНОГО кадра (основа + цепи + SECURE), два варианта анимации (~2.7 с,
цикл PERIOD_SEC = 30 с):
- «diverge» (шапки): цепи справа-сверху/слева-снизу плавно расходятся, SECURE делает
  оборот, цепи сходятся;
- «retract» (телефон-макет на главной, аватарки ботов): каждая из 4 дорожек — своя
  картинка под SVG-маской; толстый штрих по осевой линии ОТ ПИНА со
  stroke-dashoffset 0→длина втягивает дорожку в её точку (пин виден всегда), SECURE
  делает оборот, дорожки вытягиваются обратно.
Раскладки: «stacked» (SIHA / VPN / SECURE — шапки, можно растянуть по ширине
`stretch`) и «wide» (проекта / SECURE в две строки — телефон-макет): та же основа
кадром 430×116, слои цепей/SECURE те же, только сдвинуты (WIDE_PLACE).
Разметка/CSS — чистые функции (тест=бой), `prefers-reduced-motion` → без анимации.
Нет файлов → ссылки без `?v=` и 404 на роуте (страница не падает).
"""
from __future__ import annotations

import base64
import functools
import hashlib
import html
from stores import project_settings as project
import itertools
from pathlib import Path

ASSET_DIR = Path(__file__).resolve().parent.parent / "frontend" / "files" / "brand"
URL_PREFIX = "/api/brand/"

# Белый список отдаваемых файлов → media type (имя из запроса в путь не попадает).
ASSETS: dict[str, str] = {
    "favicon.ico": "image/x-icon",
    "favicon-32.png": "image/png",
    "favicon-64.png": "image/png",
    "apple-touch-icon.png": "image/png",
    "logo-256.png": "image/png",
    "sv-shield.webp": "image/webp",
    "logo-main.webp": "image/webp",
    "logo-wide-main.webp": "image/webp",
    "logo-tr.webp": "image/webp",
    "logo-bl.webp": "image/webp",
    "logo-sec.webp": "image/webp",
    "logo-wire-a.webp": "image/webp",
    "logo-wire-b.webp": "image/webp",
    "logo-wire-c.webp": "image/webp",
    "logo-wire-d.webp": "image/webp",
    "logo-wire-d-wide.webp": "image/webp",
    "logo-bl-wide.webp": "image/webp",
    "logo-bl-ext.webp": "image/webp",
    # Баннер приветствия бота (анимация бренда, зацикленная) — см. bot_content.banner_url.
    "bot-banner.mp4": "video/mp4",
}

# Знак-иконка (квадрат, прозрачный фон): щит SV (картинка владельца, сломанная вторая S
# убрана) — фавикон, телефон-макет, модалка входа.
MARKS = {"sv": "sv-shield.webp"}
# Щит в телефоне-макете «дышит» (владелец, ноя-2026): мягкое свечение плавно появляется и
# гаснет, щит чуть увеличивается и уменьшается — В ПРОТИВОФАЗЕ (щит больше всего, когда
# свечения нет, и наоборот). Свечение — размытая копия щита за ним.
PULSE_SEC = 6.0                               # полный цикл (медленно, по просьбе владельца)
PULSE_SCALE = 1.05                            # щит на пике
PULSE_GLOW = 0.85                             # непрозрачность свечения на пике
PULSE_GLOW_SCALE = 1.04                       # свечение чуть шире щита
PULSE_BLUR_K = 0.085                          # радиус размытия = 8.5% размера знака

LOGO_ASPECT = 243 / 173                       # ширина/высота слоёв (кадр исходника)
SEC_ORIGIN = (49.79, 81.5)                    # ось оборота SECURE, % слоя
PERIOD_SEC = 30.0                             # цикл: анимация ~2.7 с, потом пауза до 30 с
DELAY_SEC = 1.0                               # первый прогон через секунду после загрузки
# Лого в телефоне-макете главной стартует на полцикла позже шапки (владелец: «не одновременно»):
# шапка — 1 с, 31 с, …; телефон — 16 с, 46 с, … (задержка — custom property --sb-dl).
PHONE_DELAY_SEC = DELAY_SEC + PERIOD_SEC / 2
# Фазы (сек от начала цикла) и сдвиг цепей (% слоя) — как в одобренном демо.
T_OUT, T_SPIN0, T_SPIN1, T_IN = 0.8, 0.6, 1.9, 2.7
DX, DY = 5, 7
PERSPECTIVE_K = 2.15                          # перспектива оборота ≈ 2.15 ширины лого (как в демо)
SM_MIN_WIDTH = 640                            # брейкпоинт «десктоп» (= Tailwind sm) для height_sm
_EASE = "animation-timing-function:cubic-bezier(.45,0,.55,1)"
VARIANTS = ("diverge", "retract")
LAYOUTS = ("stacked", "wide")

# Вариант «retract»: 4 дорожки (tr: a/b, bl: c/d) в координатах кадра 243×173 —
# (центр пина, длина осевой, осевая ОТ ПИНА к дальнему концу через «•••»). Осевые
# сняты с картинки (геодезическое расстояние от пина внутри дорожки), длина = сумма
# отрезков ломаной (= getTotalLength в браузере).
FRAME_W, FRAME_H = 243, 173
WIRES: dict[str, tuple[tuple[float, float], float, str]] = {
    "a": ((225.5, 65.5), 172.3,
          "M225.5 65.5 L224.8 45.4 L220.3 32.2 L211.9 22.2 L199.2 14.8 L190.6 13.1 L88.9 12.5"),
    "b": ((214.5, 72.5), 133.8,
          "M214.5 72.5 L214.5 51.2 L212.7 42.5 L207.6 34 L197.7 26.3 L188.3 24 L116.8 23.5"),
    "c": ((17.5, 105.5), 173.9,
          "M17.5 105.5 L17.6 123.2 L21 136.2 L24.6 142.2 L29.7 147.6 L40.5 154.9 L52.5 157.5 "
          "L131.6 158.1 L147.2 157.3 L153 157.5 L154.5 159.5"),
    "d": ((28.5, 98.5), 62.4,
          "M28.5 98.5 L28.9 122.8 L32.5 133.6 L35.8 138.2 L40.7 142.2 L48.4 145.6 L53.3 145.9 "
          "L54.1 147.1"),
}
# Раскладка «wide»: основа «проекта» (logo-wide-main.webp, кадр 430×116; связка I–V
# разрезана) + те же слои кадра 243×173, поставленные в точки (x, y) широкого кадра.
WIDE_W, WIDE_H = 430, 116
WIDE_PLACE = {"tr": (191, -4), "bl": (-4, -52), "sec": (90, -52)}
WIRE_GROUP = {"a": "tr", "b": "tr", "c": "bl", "d": "bl"}
# Цепь d (верхняя из нижней пары) в оригинале уходила под SECURE; в «wide» SECURE сдвинут,
# поэтому d ДОРИСОВАНА (сечением/цветами параллельной c): своя картинка/осевая. Длина — как у
# верхней пары: внутренняя цепь короче внешней (линия кончается на 15 px раньше) + одна точка.
WIRE_D_WIDE = ((28.5, 98.5), 133.2,
               "M28.5 98.5 L28.9 122.8 L32.5 133.6 L35.8 138.2 L40.7 142.2 L48.4 145.6 L53.3 145.9 "
               "L125.5 146.1")
# Шапки («diverge»): при расхождении цепей продолжение d выезжает из-под SECURE —
# отдельный слой logo-bl-ext.webp едет вместе с bl, но обрезан неподвижной границей
# у конца d (в покое не виден).
BL_EXT_CLIP_X = 54.5
# Шапки сайта (лендинг/документы/ЛК): высота 44 px (моб.) / 52 px (с SM_MIN_WIDTH), по
# ширине ×1.8 (владелец: «длиннее при той же высоте»). Слои шапки обязаны покрывать это на
# ретине БЕЗ растяжения браузером (ширина картинки ≥ ширина лого × MAX_DPR), иначе буквы
# мылятся (жалоба «SECURE размыто, во время круга чётко», ноя-2026: слои были 169 px).
HEADER_H, HEADER_H_SM, HEADER_STRETCH = 44, 52, 1.8
HEADER_LAYERS = ("logo-main.webp", "logo-tr.webp", "logo-bl.webp", "logo-bl-ext.webp",
                 "logo-sec.webp")
MAX_DPR = 3
WIRE_STROKE = 11                              # ширина штриха маски (дорожка ≈6 + мягкий край)
PIN_R = 5.5                                   # круг маски вокруг пина — виден всегда
_UID = itertools.count(1)                     # уникальные id масок (несколько лого на странице)


def asset_path(name: str) -> Path | None:
    """Путь к ассету из белого списка или None (нет в списке / нет файла)."""
    if name not in ASSETS:
        return None
    p = ASSET_DIR / name
    return p if p.is_file() else None


@functools.cache
def asset_version(name: str) -> str:
    """Короткий хеш содержимого для cache-busting; '' если файла нет."""
    p = asset_path(name)
    if p is None:
        return ""
    try:
        return hashlib.sha256(p.read_bytes()).hexdigest()[:10]
    except OSError:
        return ""


def asset_url(name: str) -> str:
    v = asset_version(name)
    return f"{URL_PREFIX}{name}" + (f"?v={v}" if v else "")


def cache_headers(name: str, requested_version: str | None) -> dict[str, str]:
    """Кэш ассета: запрос с актуальным ?v= → навсегда (immutable), иначе — сутки
    (старый/пустой v после смены файла не должен залипнуть в кэше на год)."""
    v = asset_version(name)
    if v and requested_version == v:
        return {"Cache-Control": "public, max-age=31536000, immutable"}
    return {"Cache-Control": "public, max-age=86400"}


def favicon_links() -> str:
    if project.revision():
        return f'<link rel="icon" href="{project.asset("favicon")}">'
    """<link>-теги фавикона для <head> (все URL — под /api/, работают и на edge)."""
    return (
        f'<link rel="icon" type="image/png" sizes="32x32" href="{asset_url("favicon-32.png")}">'
        f'<link rel="apple-touch-icon" sizes="180x180" href="{asset_url("apple-touch-icon.png")}">'
    )


def _pct(t: float) -> str:
    return f"{t / PERIOD_SEC * 100:.3f}%"


def logo_css(cls: str = "siha-brand") -> str:
    """CSS лого (без <style>). Размер — из custom properties, которые ставит
    logo_html: --sb-h (высота) и опц. --sb-hs (высота с SM_MIN_WIDTH px) → лого
    адаптивное без JS; ширина = высота × --sb-a (пропорция кадра × stretch),
    перспектива оборота SECURE = высота × --sb-pk.
    Ключевые кадры — абсолютное время фаз в цикле PERIOD_SEC."""
    anim = f"{PERIOD_SEC:g}s infinite var(--sb-dl,{DELAY_SEC:g}s)"
    persp = round(LOGO_ASPECT * PERSPECTIVE_K, 3)
    rot = f"transform:perspective(calc(var(--sb-c) * var(--sb-pk,{persp}))) rotateY({{}}deg)"
    return (
        f".{cls}{{--sb-c:var(--sb-h,44px);position:relative;display:inline-block;"
        "vertical-align:middle;flex:none;line-height:0;"
        f"height:var(--sb-c);width:calc(var(--sb-c) * var(--sb-a,{LOGO_ASPECT:.4f}))}}"
        f"@media (min-width:{SM_MIN_WIDTH}px){{.{cls}{{--sb-c:var(--sb-hs,var(--sb-h,44px))}}}}"
        f".{cls} img{{position:absolute;left:0;top:0;width:100%;height:100%;max-width:none;"
        "user-select:none;-webkit-user-drag:none;pointer-events:none}"
        f".{cls} .sb-tr{{animation:{cls}Tr {anim}}}"
        f".{cls} .sb-bl{{animation:{cls}Bl {anim}}}"
        f".{cls} .sb-sec{{transform-origin:{SEC_ORIGIN[0]:.2f}% {SEC_ORIGIN[1]:.2f}%;"
        f"animation:{cls}Sec {anim}}}"
        f"@keyframes {cls}Tr{{0%{{transform:translate(0,0);{_EASE}}}"
        f"{_pct(T_OUT)}{{transform:translate({DX}%,-{DY}%);{_EASE}}}"
        f"{_pct(T_SPIN1)}{{transform:translate({DX}%,-{DY}%);{_EASE}}}"
        f"{_pct(T_IN)},100%{{transform:translate(0,0)}}}}"
        f"@keyframes {cls}Bl{{0%{{transform:translate(0,0);{_EASE}}}"
        f"{_pct(T_OUT)}{{transform:translate(-{DX}%,{DY}%);{_EASE}}}"
        f"{_pct(T_SPIN1)}{{transform:translate(-{DX}%,{DY}%);{_EASE}}}"
        f"{_pct(T_IN)},100%{{transform:translate(0,0)}}}}"
        f"@keyframes {cls}Sec{{0%,{_pct(T_SPIN0)}{{{rot.format(0)};{_EASE}}}"
        f"{_pct(T_SPIN1)},100%{{{rot.format(360)}}}}}"
        + wires_css(cls) +
        f".{cls}--static img,.{cls}--static .sb-w{{animation:none!important}}"
        f"@media (prefers-reduced-motion:reduce){{.{cls} img,.{cls} .sb-w{{animation:none!important}}}}"
    )


def wires_css(cls: str = "siha-brand") -> str:
    """CSS варианта «retract»: на каждую дорожку — dasharray «длина, 2×длина» и свои
    ключевые кадры dashoffset 0 → длина (втянулась в пин) → 0 в тех же фазах, что
    у «diverge» (без pathLength — его старые Safari не масштабируют)."""
    anim = f"{PERIOD_SEC:g}s infinite var(--sb-dl,{DELAY_SEC:g}s)"
    out = [
        f".{cls} .sb-wires{{position:absolute;left:0;top:0;width:100%;height:100%;"
        "overflow:visible;pointer-events:none}"
        f".{cls} .sb-w{{fill:none;stroke:#fff;stroke-width:{WIRE_STROKE};"
        "stroke-linecap:round;stroke-linejoin:round}"
        f".{cls} .sb-blx{{position:absolute;left:0;top:0;width:100%;height:100%;pointer-events:none;"
        f"clip-path:inset(0 {(FRAME_W - BL_EXT_CLIP_X) / FRAME_W * 100:.3f}% 0 0)}}"
    ]
    wires = dict(WIRES)
    wires["dw"] = WIRE_D_WIDE
    for k, (_pin, length, _d) in wires.items():
        n = f"{cls}W{k}"
        out.append(
            f".{cls} .sb-w{k}{{stroke-dasharray:{length:g} {2 * length:g};animation:{n} {anim}}}"
            f"@keyframes {n}{{0%{{stroke-dashoffset:0;{_EASE}}}"
            f"{_pct(T_OUT)}{{stroke-dashoffset:{length:g};{_EASE}}}"
            f"{_pct(T_SPIN1)}{{stroke-dashoffset:{length:g};{_EASE}}}"
            f"{_pct(T_IN)},100%{{stroke-dashoffset:0}}}}"
        )
    return "".join(out)


def logo_size(height: int, aspect: float = LOGO_ASPECT) -> tuple[int, int]:
    """(ширина, высота) лого в px по высоте; высота не меньше 1."""
    h = max(1, int(height))
    return round(h * aspect), h


def _frame(layout: str) -> tuple[int, int]:
    return (FRAME_W, FRAME_H) if layout == "stacked" else (WIDE_W, WIDE_H)


def _placed(layer: str, layout: str) -> str:
    """Стиль слоя кадра 243×173 внутри широкого кадра (позиция и размер в %)."""
    if layout == "stacked":
        return ""
    x, y = WIDE_PLACE[layer]
    return (f' style="left:{x / WIDE_W * 100:.3f}%;top:{y / WIDE_H * 100:.3f}%;'
            f'width:{FRAME_W / WIDE_W * 100:.3f}%;height:{FRAME_H / WIDE_H * 100:.3f}%"')


def _img(cls: str, name: str, w: int, h: int, style: str = "") -> str:
    return (f'<img class="{cls}" src="{asset_url(name)}" alt="" width="{w}" height="{h}" '
            f'decoding="async" draggable="false"{style}>')


def wires_svg(uid: str, layout: str = "stacked") -> str:
    """SVG поверх основы (вариант «retract»): 4 дорожки, каждая под своей маской
    (штрих по осевой от пина + круг пина). Координаты дорожек — кадр 243×173; в
    раскладке «wide» группа сдвигается translate (маски userSpaceOnUse едут вместе)."""
    fw, fh = _frame(layout)
    masks, images = [], []
    for k, spec in WIRES.items():
        cls_k, img_name = k, f"logo-wire-{k}.webp"
        if layout == "wide" and k == "d":                # дорисованная до SECURE
            spec, cls_k, img_name = WIRE_D_WIDE, "dw", "logo-wire-d-wide.webp"
        (px, py), _length, d = spec
        mid = f"{uid}{k}"
        masks.append(
            f'<mask id="{mid}" maskUnits="userSpaceOnUse" x="-20" y="-20" '
            f'width="{FRAME_W + 40}" height="{FRAME_H + 40}">'
            f'<path class="sb-w sb-w{cls_k}" d="{d}"/>'
            f'<circle cx="{px:g}" cy="{py:g}" r="{PIN_R:g}" fill="#fff"/></mask>')
        img = (f'<image href="{asset_url(img_name)}" x="0" y="0" width="{FRAME_W}" '
               f'height="{FRAME_H}" preserveAspectRatio="none" mask="url(#{mid})"/>')
        if layout == "wide":
            dx, dy = WIDE_PLACE[WIRE_GROUP[k]]
            img = f'<g transform="translate({dx} {dy})">{img}</g>'
        images.append(img)
    return (f'<svg class="sb-wires" viewBox="0 0 {fw} {fh}" preserveAspectRatio="none" '
            f'aria-hidden="true" focusable="false">{"".join(masks)}{"".join(images)}</svg>')


def logo_html(height: int = 44, *, height_sm: int | None = None, animated: bool = True,
              variant: str = "diverge", layout: str = "stacked", stretch: float = 1.0,
              delay: float | None = None, label: str | None = None, cls: str = "siha-brand",
              uid: str | None = None) -> str:
    """Лого «проекта SECURE». variant: «diverge» (цепи расходятся/сходятся, шапки) или
    «retract» (цепи втягиваются в точки и вытягиваются обратно). layout: «stacked»
    (SIHA / VPN / SECURE) или «wide» (проекта / SECURE). stretch — растянуть по ширине
    при той же высоте (шапки: HEADER_STRETCH). height_sm — высота с SM_MIN_WIDTH px (десктоп);
    animated=False — статичный (футер). delay — старт анимации, с (по умолчанию DELAY_SEC;
    телефон-макет — PHONE_DELAY_SEC, чтобы не совпадал с шапкой). Текст бренда — в aria-label."""
    if label is None:
        label=project.brand()
    if project.revision():
        return (f'<img class="project-mark" src="{project.asset("logo")}" '
                f'alt="{html.escape(label,quote=True)}" style="height:{int(height)}px;width:auto;max-width:100%">')
    if variant not in VARIANTS:
        raise ValueError(f"unknown logo variant: {variant!r}")
    if layout not in LAYOUTS:
        raise ValueError(f"unknown logo layout: {layout!r}")
    fw, fh = _frame(layout)
    aspect = fw / fh * min(3.0, max(0.5, float(stretch)))
    w, h = logo_size(height, aspect)
    size = f"--sb-h:{h}px"
    if height_sm:
        size += f";--sb-hs:{logo_size(height_sm, aspect)[1]}px"
    size += f";--sb-a:{aspect:.4f}"
    if delay is not None:
        size += f";--sb-dl:{max(0.0, float(delay)):g}s"
    if layout == "wide":                   # SECURE того же размера, что в «stacked» той же высоты кадра
        size += f";--sb-pk:{LOGO_ASPECT * PERSPECTIVE_K * FRAME_H / fh:.3f}"
    klass = cls if animated else f"{cls} {cls}--static"
    main = "logo-main.webp" if layout == "stacked" else "logo-wide-main.webp"
    body = _img("sb-main", main, w, h)
    if variant == "retract" and animated:
        body += wires_svg(uid or f"sbw{next(_UID)}", layout)
    else:
        body += _img("sb-tr", "logo-tr.webp", w, h, _placed("tr", layout))
        if layout == "wide":                           # c + дорисованная d
            body += _img("sb-bl", "logo-bl-wide.webp", w, h, _placed("bl", layout))
        else:
            body += _img("sb-bl", "logo-bl.webp", w, h)
            if animated:                               # продолжение d выезжает из-под SECURE
                body += f'<span class="sb-blx">{_img("sb-bl", "logo-bl-ext.webp", w, h)}</span>'
    body += _img("sb-sec", "logo-sec.webp", w, h, _placed("sec", layout))
    return (
        f'<span class="{klass}" role="img" aria-label="{html.escape(label, quote=True)}" '
        f'style="{size}">{body}</span>'
    )


LOADER_LOGO_H = 72                            # лого в лоадере Mini App («Открываем личный кабинет…»)
LOADER_DELAY_SEC = 0.2                        # лоадер виден недолго — анимация почти сразу


def loader_logo_html() -> str:
    """Лого лоадера Mini App: тот же анимированный лого, что в шапках (×HEADER_STRETCH),
    крупнее и со стартом анимации почти сразу."""
    return logo_html(LOADER_LOGO_H, stretch=HEADER_STRETCH, delay=LOADER_DELAY_SEC)


def header_logo_html(*, sm: bool = True) -> str:
    """Лого шапки сайта (единые размеры для лендинга/документов/ЛК). sm=False — без
    увеличения на десктопе (шапка ЛК узкая, max-w-md)."""
    return logo_html(HEADER_H, height_sm=HEADER_H_SM if sm else None, stretch=HEADER_STRETCH)


def icon_css() -> str:
    """CSS «дыхания» знака (icon_html(pulse=True)): обёртка плавно чуть увеличивается и
    уменьшается (scale), свечение — размытая копия щита за ним — плавно появляется и гаснет
    в противофазе к scale. Анимируются только transform/opacity (дёшево); filter статичный.
    reduced-motion → статика со свечением (как на старте цикла)."""
    t = f"{PULSE_SEC:g}s ease-in-out infinite"
    return (
        ".sv-pulse{position:relative;display:inline-block;vertical-align:middle;line-height:0;"
        f"animation:svBreath {t}}}"
        ".sv-pulse img{position:absolute;left:0;top:0;width:100%;height:100%;max-width:none;"
        "pointer-events:none;user-select:none;-webkit-user-drag:none}"
        ".sv-pulse .sv-glow{filter:blur(var(--sv-blur,7px)) saturate(1.6) brightness(1.35);"
        f"opacity:{PULSE_GLOW:g};transform:scale({PULSE_GLOW_SCALE:g});animation:svGlow {t}}}"
        f"@keyframes svBreath{{0%,100%{{transform:scale(1)}}50%{{transform:scale({PULSE_SCALE:g})}}}}"
        # противофаза: свечение максимально, когда щит обычного размера, и гаснет к пику scale
        f"@keyframes svGlow{{0%,100%{{opacity:{PULSE_GLOW:g}}}50%{{opacity:0}}}}"
        "@media (prefers-reduced-motion:reduce){.sv-pulse,.sv-pulse .sv-glow{animation:none}}"
    )


def icon_html(px: int = 28, *, mark: str = "sv", label: str = "", pulse: bool = False) -> str:
    """Знак-иконка (квадрат, прозрачный фон): mark «sv» — щит SV (он же фавикон).
    pulse=True — «дышит» (телефон-макет главной; стиль — icon_css())."""
    if project.revision():
        return logo_html(px,label=label)
    if mark not in MARKS:
        raise ValueError(f"unknown mark: {mark!r}")
    n = max(1, int(px))
    aria = (f'alt="{html.escape(label, quote=True)}"' if label
            else 'alt="" aria-hidden="true"')
    src = asset_url(MARKS[mark])
    if pulse:
        blur = max(2, round(n * PULSE_BLUR_K))
        return (
            f'<span class="sv-pulse" style="width:{n}px;height:{n}px;--sv-blur:{blur}px">'
            f'<img class="sv-glow" src="{src}" alt="" aria-hidden="true" decoding="async" draggable="false">'
            f'<img class="sv-mark" src="{src}" {aria} decoding="async" draggable="false">'
            "</span>"
        )
    return (
        f'<img src="{src}" width="{n}" height="{n}" {aria} '
        'decoding="async" draggable="false" '
        f'style="display:inline-block;vertical-align:middle;width:{n}px;height:{n}px">'
    )


@functools.lru_cache(maxsize=1)
def favicon_svg() -> str | None:
    """Совместимость со старым `/favicon.svg`: SVG-обёртка над PNG-фавиконом
    (страницы на него больше не ссылаются; внешние/кэшированные ссылки не ломаются).
    PNG — data URI: SVG-как-картинка внешние ресурсы не грузит. Нет файла → None."""
    p = asset_path("favicon-64.png")
    if p is None:
        return None
    b64 = base64.b64encode(p.read_bytes()).decode()
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
        f'<image href="data:image/png;base64,{b64}" width="64" height="64"/></svg>'
    )
