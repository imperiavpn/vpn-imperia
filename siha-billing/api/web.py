"""Public preview and the VPN Imperia customer API."""
import base64
from contextlib import asynccontextmanager
import hmac
import json
import logging

import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from prometheus_fastapi_instrumentator import Instrumentator

from api.draw_profile import router as draw_router
from api.customer import router as customer_router
from core import app_registry, auth, brand as _brand, business_settings, config, db, metrics, security_headers
from core.device_access import TOKEN
from core.utils import real_ip as _real_ip
from stores import landing_store, sub_cache, subscriptions, subscription_devices

log = logging.getLogger("web")


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.db = await db.create_pool()
    try:
        business_settings.start_subscriber()
        yield
    finally:
        metrics.mark_process_dead()
        await app.state.db.close()


metrics.init_multiprocess_dir()
app = FastAPI(title="VPN Imperia Cabinet", lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)
# Sprint 5.A: security headers middleware (HSTS, CSP на HTML, anti-clickjacking).
app.middleware("http")(security_headers.security_headers_middleware)


@app.middleware("http")
async def local_preview(request, call_next):
    """Allow only the private draw profile, signed subscription GET and local previews."""
    path = request.url.path
    if path.startswith("/api/v1/") and any(
        request.method in route.methods and route.path_regex.fullmatch(path)
        for route in customer_router.routes
    ):
        return await call_next(request)
    if path == "/api/draw" and request.method in {"GET", "POST"}:
        return await call_next(request)
    if request.method not in {"GET", "HEAD"} or not (
        path in {"/draw", "/api/csrf", "/", "/pricing", "/health", "/health/ready", "/metrics", "/favicon.ico"}
        or path.startswith("/api/brand/")
        or (request.method == "GET" and path.startswith("/sub/") and TOKEN.fullmatch(path[5:]))
    ):
        return JSONResponse({"status": "disabled", "profile": config.PROFILE}, status_code=403)
    return await call_next(request)



app.include_router(draw_router)
app.include_router(customer_router)
CSRF_COOKIE_NAME = "siha_csrf"
CSRF_HEADER_NAME = "X-CSRF-Token"


def _session_samesite() -> str:
    """SameSite для сессионной куки. На проде (https) — `none`, чтобы ЛК
    открывался внутри cross-site iframe Telegram Desktop (меню-кнопка «Сайт» —
    Telegram Web App): `Lax` не отправляется в cross-site iframe → юзер лендил
    на логин. CSRF держит подписанный double-submit токен (csrf_middleware),
    не SameSite. На локалке (http) — `lax`: браузер отвергает `None` без
    `Secure`, а iframe-сценария там нет."""
    return "none" if config.CABINET_BASE_URL.startswith("https") else "lax"
@app.middleware("http")
async def csrf_middleware(request: Request, call_next):
    """Require a signed double-submit token for every API mutation."""
    if (
        request.method in ("POST", "PUT", "DELETE", "PATCH")
        and request.url.path.startswith("/api/")
    ):
        header_token = request.headers.get(CSRF_HEADER_NAME, "")
        cookie_token = request.cookies.get(CSRF_COOKIE_NAME, "")
        if not header_token or not cookie_token:
            log.warning("CSRF reject: %s %s — missing header/cookie",
                        request.method, request.url.path)
            return JSONResponse(
                {"status": "error", "msg": "CSRF токен отсутствует. Обновите страницу."},
                status_code=403,
            )
        if not header_token.isascii() or not cookie_token.isascii() or not hmac.compare_digest(header_token, cookie_token):
            log.warning("CSRF reject: %s %s — header != cookie",
                        request.method, request.url.path)
            return JSONResponse(
                {"status": "error", "msg": "CSRF токен не совпал. Обновите страницу."},
                status_code=403,
            )
        if not auth.verify_csrf_token(cookie_token):
            log.warning("CSRF reject: %s %s — invalid signature",
                        request.method, request.url.path)
            return JSONResponse(
                {"status": "error", "msg": "CSRF токен невалиден. Обновите страницу."},
                status_code=403,
            )
    return await call_next(request)


@app.get("/api/csrf")
async def issue_csrf_endpoint():
    """Выдать свежий CSRF-токен. JS-код в HTML делает fetch('/api/csrf') при
    загрузке страницы и сохраняет токен. samesite=none на https (иначе кука не
    долетит в cross-site iframe Telegram Desktop → POST-действия в ЛК-webview
    падают с CSRF 403). Защита double-submit не страдает: атакующий всё равно
    НЕ может прочитать значение куки, чтобы подделать X-CSRF-Token header."""
    token = auth.issue_csrf_token()
    resp = JSONResponse(
        {"token": token},
        # ИСПРАВЛЕНИЕ: Запрещаем кэшировать этот ответ. Safari на iOS (и иногда прокси)
        # любят кэшировать GET-запросы. Если закэшируют, токен перестанет обновляться
        # при возврате с Platega, и вылезет ошибка "CSRF токен отсутствует".
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"}
    )
    resp.set_cookie(
        CSRF_COOKIE_NAME, token,
        httponly=False,   # JS должен прочитать cookie
        samesite=_session_samesite(),
        secure=True,
        path="/",
        max_age=24 * 3600,
    )
    return resp

# Sprint 1.D.1: авто-instrumentation HTTP-роутов
# (http_requests_total, http_request_duration_seconds — с labels по handler).
# /metrics endpoint вынесен ниже отдельно — Instrumentator.expose() умеет
# только single-process REGISTRY, нам нужен multiprocess collector.
_instrumentator = Instrumentator(
    should_group_status_codes=True,    # 2xx/4xx/5xx вместо точных кодов = меньше cardinality
    should_ignore_untemplated=True,    # игнорируем 404-маршруты
    excluded_handlers=["/metrics", "/health", "/health/ready"],
)
_instrumentator.instrument(app)


@app.get("/metrics", include_in_schema=False)
async def _metrics(request: Request):
    """Prometheus-format метрики. В multi-worker режиме (PROMETHEUS_MULTIPROC_DIR
    задан) — агрегирует значения по всем worker-процессам.

    Агрегация уходит в отдельный ПОТОК и кэшируется на METRICS_CACHE_TTL_SEC
    (`metrics.metrics_response_body_cached`). Раньше она выполнялась синхронно
    в корутине и mmap'ила ВСЕ .db файлы каталога → блокировка event loop на
    десятки-сотни мс, растущая с числом файлов; а эндпоинт без auth делал эту
    дорогую операцию доступной кому угодно (amplification-DoS + утечка
    бизнес-метрик). `METRICS_ALLOW_IPS`, если задан, ограничивает источники.
    """
    if not metrics.metrics_access_allowed(_real_ip(request)):
        # 404, а не 403 — не подтверждаем существование эндпоинта.
        return Response(status_code=404)
    body, content_type = await metrics.metrics_response_body_cached()
    return Response(content=body, media_type=content_type)


@app.get("/health", include_in_schema=False)
async def _health():
    """Liveness-проба для nginx/мониторинга. Не трогает БД, просто 200.
    Отвечает «жив ли процесс» — если /health 500, перезапустить процесс."""
    return {"status": "ok"}


@app.get("/health/ready", include_in_schema=False)
async def _health_ready():
    """Readiness-проба: реальные проверки зависимостей. 503 если что-то
    не доступно — nginx-upstream может вывести этот worker из ротации.
    Проверяем:
      • Postgres: SELECT 1 (~1ms)
      • Redis sub_cache: PING (~1ms)
    Xray-панели НЕ проверяем — они на удалённых хостах, проверка может
    тянуться секунды; для них есть собственные probes."""
    issues = []
    # DB
    try:
        async with app.state.db.acquire() as conn:
            await conn.fetchval("SELECT 1")
    except Exception as e:
        issues.append(f"db: {type(e).__name__}")
    # Redis (sub_cache db)
    try:
        r = await sub_cache._get_redis()
        await r.ping()
    except Exception as e:
        issues.append(f"redis: {type(e).__name__}")
    if issues:
        return JSONResponse(
            {"status": "degraded", "issues": issues}, status_code=503,
        )
    return {"status": "ready"}


@app.get("/sub/{token}", include_in_schema=False)
async def imperia_subscription(request: Request, token: str):
    headers = {"Cache-Control": "private, no-store", "Vary": "X-HWID"}
    hwids = request.headers.getlist("x-hwid")
    try:
        async with request.app.state.db.acquire() as conn:
            result = await subscription_devices.fetch_subscription(
                conn, token, hwids[0] if len(hwids) == 1 else None,
                nodes=getattr(request.app.state, "subscription_nodes", subscription_devices.NODES),
            )
    except Exception as exc:
        log.warning("Subscription unavailable (%s)", type(exc).__name__)
        return JSONResponse([], status_code=503, headers=headers)
    if result is None:
        return JSONResponse([], status_code=404, headers=headers)
    profiles, update_hours = result
    headers["profile-update-interval"] = str(update_hours)
    return JSONResponse(profiles, status_code=200 if profiles else 503, headers=headers)



def _qr_data_uri(text: str, max_level: str = "H") -> str:
    """Render a QR locally, with no external encoder."""
    try:
        import io as _io

        import qrcode as _qrcode
        from qrcode.exceptions import DataOverflowError as _Overflow
        _C = _qrcode.constants
        _order = [_C.ERROR_CORRECT_H, _C.ERROR_CORRECT_Q,
                  _C.ERROR_CORRECT_M, _C.ERROR_CORRECT_L]
        _lvl_idx = {"H": 0, "Q": 1, "M": 2, "L": 3}.get(max_level, 0)
        qr = None
        for _ec in _order[_lvl_idx:]:
            try:
                _q = _qrcode.QRCode(error_correction=_ec, border=4)
                _q.add_data(text)
                _q.make(fit=True)
                qr = _q
                break
            except _Overflow:
                continue
        if qr is None:  # страховка: данные не влезли даже в L (не должно случаться)
            qr = _qrcode.QRCode(error_correction=_C.ERROR_CORRECT_L, border=4)
            qr.add_data(text)
            qr.make(fit=True)
        # Высокое разрешение (~2560px, QHD/2K): box_size = target / общее число
        # модулей (с «тихой зоной»). Крупный исходник → чёткие модули при показе
        # на любом экране. PNG чёрно-белый → data-uri всё равно лёгкий.
        _total_modules = qr.modules_count + qr.border * 2
        qr.box_size = max(8, round(2560 / _total_modules))
        img = qr.make_image(fill_color="black", back_color="white")
        buf = _io.BytesIO()
        img.save(buf, format="PNG")
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception as e:
        log.warning("qr data-uri fail: %s", e)
        return ""


_SUPPORT_EMAIL_JS = """
<script>
function _sihaFlashCopied(){
  var n = document.getElementById('siha-copy-toast');
  if(!n){
    n = document.createElement('div');
    n.id = 'siha-copy-toast';
    n.style.cssText = 'position:fixed;left:50%;top:5vh;transform:translateX(-50%);'
      + 'background:#111827;color:#fff;border:1px solid #374151;padding:8px 14px;'
      + 'border-radius:12px;font-size:13px;z-index:9999;opacity:0;'
      + 'transition:opacity .2s;pointer-events:none';
    document.body.appendChild(n);
  }
  n.textContent = 'Почта скопирована ✓';
  n.style.opacity = '1';
  clearTimeout(window._sihaCopyTimer);
  window._sihaCopyTimer = setTimeout(function(){ n.style.opacity = '0'; }, 1600);
}
function copySupportEmail(email){
  var ok = false;
  try { navigator.clipboard.writeText(email); ok = true; } catch(e){}
  if(!ok){
    try {
      var t = document.createElement('textarea');
      t.value = email; t.style.position = 'fixed'; t.style.opacity = '0';
      document.body.appendChild(t); t.focus(); t.select();
      ok = document.execCommand('copy');
      document.body.removeChild(t);
    } catch(e2){}
  }
  if(ok){ _sihaFlashCopied(); }
  return false;
}
</script>
"""


# ─── Бренд VPN Imperia (единый для сайта, кабинета, doc-страниц) ───
# Лого «SIHA VPN SECURE» (анимированные слои) и знак «щит VS» — core/brand.py
# (картинки владельца, отдаются по /api/brand/* → видны и через edge-домены ЛК).
# Значения вставляются в .format-шаблоны как значения → их скобки не парсятся.


def _flag_svg(code: str) -> str:
    """Инлайн-SVG флага (эмодзи-флаги не рендерятся на Windows — показывает
    буквы, поэтому рисуем векторно). Размер = высоте текста (16×11), чёткие
    границы (crispEdges, без размытия). Поддержаны lv/nl/us/fr/fi."""
    flags = {
        "lv": '<rect width="20" height="14" fill="#9d2235"/>'
              '<rect y="5.6" width="20" height="2.8" fill="#fff"/>',
        "nl": '<rect width="20" height="14" fill="#21468b"/>'
              '<rect width="20" height="9.33" fill="#fff"/>'
              '<rect width="20" height="4.67" fill="#ae1c28"/>',
        "us": '<rect width="20" height="14" fill="#b22234"/>'
              '<rect y="2" width="20" height="2" fill="#fff"/>'
              '<rect y="6" width="20" height="2" fill="#fff"/>'
              '<rect y="10" width="20" height="2" fill="#fff"/>'
              '<rect width="9" height="8" fill="#3c3b6e"/>',
        "fr": '<rect width="20" height="14" fill="#ef4135"/>'
              '<rect width="13.34" height="14" fill="#fff"/>'
              '<rect width="6.67" height="14" fill="#0055a4"/>',
        # Финляндия 18:11, синий скандинавский крест (верт. 5–8, гориз. 4–7 из 18×11)
        "fi": '<rect width="20" height="14" fill="#fff"/>'
              '<rect x="5.56" width="3.33" height="14" fill="#002f6c"/>'
              '<rect y="5.09" width="20" height="3.82" fill="#002f6c"/>',
    }
    body = flags.get(code, "")
    if not body:
        return ""
    return (
        '<span class="inline-block align-middle overflow-hidden" '
        'style="width:16px;height:11px;border-radius:2px;box-shadow:0 0 0 1px rgba(255,255,255,.12)">'
        '<svg width="16" height="11" viewBox="0 0 20 14" preserveAspectRatio="none" '
        'shape-rendering="crispEdges" style="display:block">' + body + '</svg></span>'
    )


_LOGO_STYLE = "<style>" + _brand.logo_css() + _brand.icon_css() + "</style>"
_FAVICON_LINKS = _brand.favicon_links()


_DOC_PAGE_BASE = """<!DOCTYPE html>
<html lang="ru">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{title_tag}</title>
    {favicon_links}
    {logo_css}
    {anim_css}
    {head_extra}
</head>
<body class="bg-gray-900 text-gray-100 min-h-screen flex flex-col">
    <!-- П.6-5: глобальный баннер публичной рекламы (kind='ad'). -->
    <div id="siha-ads-strip" class="hidden"></div>
    <header class="bg-gray-800/95 backdrop-blur border-b border-gray-700 sticky top-0 z-30">
        <div class="max-w-4xl mx-auto px-4 py-3 sm:py-2 flex items-center justify-between">
            <a href="/" class="inline-flex items-center" aria-label="VPN Imperia — на главную">{logo_html}</a>
            <nav class="flex items-center gap-4 text-sm text-gray-300">
                <a href="/pricing" class="hidden sm:inline hover:text-white transition">Тарифы</a>
                <a href="/" class="inline-flex bg-gradient-to-r from-green-500 to-blue-600 hover:from-green-400 hover:to-blue-500 text-white font-semibold px-4 py-2 rounded-xl transition shadow-lg shadow-blue-600/20">Кабинет</a>
            </nav>
        </div>
    </header>
    <div class="sticky top-14 z-20 bg-gray-900/90 backdrop-blur border-b border-gray-800">
        <div class="max-w-3xl mx-auto px-4 py-2">
            <a href="/" class="inline-flex items-center gap-2 text-sm text-gray-300 hover:text-white transition">
                <i class="fa-solid fa-house"></i> На главную
            </a>
        </div>
    </div>
    <main class="max-w-3xl w-full mx-auto px-4 py-8 siha-fade flex-1">
        <h1 class="text-3xl font-extrabold mb-6"><span class="siha-grad">{title}</span></h1>
        <div class="prose prose-invert max-w-none text-gray-200 leading-relaxed">
{body}
        </div>
    </main>
    <footer class="border-t border-gray-800 mt-12">
        <div class="max-w-4xl mx-auto px-4 py-6 text-sm text-gray-500 flex flex-col sm:flex-row flex-wrap gap-4 justify-between items-center">
            <span>© VPN Imperia</span>
            <div class="flex flex-wrap gap-4 justify-center">
                <a href="/pricing" class="hover:text-gray-300">Тарифы</a>
            </div>
            <div class="flex flex-wrap gap-4 justify-center">
                <a href="{support_url}" target="_blank" rel="noopener" class="text-cyan-400 hover:text-cyan-300"><i class="fa-solid fa-headset mr-1"></i>Поддержка</a>
                <span role="button" tabindex="0" onclick="copySupportEmail('{support_email}')" title="Нажмите, чтобы скопировать" style="user-select:all;cursor:pointer" class="hover:text-gray-300"><i class="fa-regular fa-envelope mr-1"></i>{support_email}</span>
            </div>
        </div>
    </footer>
    {support_js}
    {ads_script}
</body>
</html>"""


def _landing_seo_head() -> str:
    """SEO-теги для главной: meta description, og:, canonical и JSON-LD с
    alternateName (легальный способ подсказать Google синонимы бренда —
    «Imperia VPN»). Скрытого keyword-stuffing НЕ делаем
    (Google за это штрафует). Общие термины (VPN/VLESS/Happ/…) — в видимом
    тексте лендинга естественной фразой, не списком."""
    import json as _json
    site = (config.CABINET_BASE_URL or "").rstrip("/")
    desc = ("VPN Imperia — VPN-сервис с личным кабинетом: подключение в "
            "пару кликов, оплата подпиской, ссылка для приложений Happ, "
            "v2RayTun и INCY (протокол VLESS). Вход через Telegram.")
    aliases = ["Imperia VPN"]
    website_ld = {
        "@context": "https://schema.org", "@type": "WebSite",
        "name": "VPN Imperia", "alternateName": aliases, "url": site + "/",
    }
    org_ld = {
        "@context": "https://schema.org", "@type": "Organization",
        "name": "VPN Imperia", "alternateName": aliases,
        "url": site + "/", "logo": site + _brand.asset_url("logo-256.png"),
    }
    return (
        f'<meta name="description" content="{desc}">\n'
        '<meta property="og:site_name" content="VPN Imperia">\n'
        '<meta property="og:title" content="VPN Imperia — личный кабинет">\n'
        f'<meta property="og:description" content="{desc}">\n'
        '<meta property="og:type" content="website">\n'
        f'<meta property="og:url" content="{site}/">\n'
        f'<link rel="canonical" href="{site}/">\n'
        f'<script type="application/ld+json">{_json.dumps(website_ld, ensure_ascii=False)}</script>\n'
        f'<script type="application/ld+json">{_json.dumps(org_ld, ensure_ascii=False)}</script>'
    )


# Единый акцент/анимации публичных страниц — в стиле лендинга и ЛК
# (градиент green→blue, мягкий fade-in). Сырая строка (реальные {}), передаётся
# как значение в .format → скобки не парсятся.
_DOC_ANIM_CSS = (
    "<style>"
    "@keyframes sihaFadeUp{from{opacity:0;transform:translateY(12px)}"
    "to{opacity:1;transform:translateY(0)}}"
    ".siha-fade{animation:sihaFadeUp .5s ease-out both}"
    ".siha-grad{background:linear-gradient(90deg,#34d399,#3b82f6);"
    "-webkit-background-clip:text;background-clip:text;color:transparent}"
    "a{transition:color .2s ease}"
    "@media (prefers-reduced-motion:reduce){.siha-fade{animation:none}}"
    "</style>"
)


def _doc_page(title: str, body: str, head_extra: str = "",
              title_full: str = "") -> str:
    """Хелпер для всех публичных doc-страниц (landing, privacy, terms,
    pricing, expired-link, message). Собирает _DOC_PAGE_BASE + JS-баннер
    рекламы через .format(). JS в _ADS_BANNER_JS хранится сырым (не через
    format), поэтому фигурные скобки внутри него не парсятся Python'ом.
    `head_extra` — доп. теги в <head> (meta description, og:, JSON-LD для SEO).
    `title_full` — полный <title> без суффикса «| VPN Imperia» (для главной, где
    бренд и так в заголовке — не дублируем). Передаются как значения, поэтому
    их фигурные скобки не парсятся .format."""
    return _DOC_PAGE_BASE.format(
        title=title, title_tag=(title_full or f"{title} | VPN Imperia"),
        body=body, ads_script="",
        support_url=config.SUPPORT_URL, support_email=config.SUPPORT_EMAIL,
        support_js=_SUPPORT_EMAIL_JS, head_extra=head_extra,
        favicon_links=_FAVICON_LINKS, logo_css=_LOGO_STYLE,
        logo_html=_brand.header_logo_html(),
        anim_css=_DOC_ANIM_CSS,
    )


# Модалка описания тарифа для /pricing (высота строки таблицы фиксирована —
# длинное описание уезжает в модалку по кнопке «Подробнее»). __DESC_JSON__
# заменяется на карту {idx: описание} при рендере. JS хранится сырым (скобки
# не парсятся .format, т.к. body передаётся как значение).
_PRICING_DESC_MODAL = """
<style>
  /* Красивый тонкий скроллбар модалки (webkit + firefox). */
  .siha-scroll{scrollbar-width:thin;scrollbar-color:#3b82f6 transparent}
  .siha-scroll::-webkit-scrollbar{width:8px}
  .siha-scroll::-webkit-scrollbar-track{background:transparent;margin:6px 0}
  .siha-scroll::-webkit-scrollbar-thumb{
    background:linear-gradient(180deg,#34d399,#3b82f6);border-radius:9999px;
    border:2px solid transparent;background-clip:padding-box}
  .siha-scroll::-webkit-scrollbar-thumb:hover{
    background:linear-gradient(180deg,#4ade80,#60a5fa);background-clip:padding-box}
  /* Markdown внутри описания */
  .md-body p{margin:.5rem 0}
  .md-body ul{list-style:disc;padding-left:1.25rem;margin:.5rem 0}
  .md-body li{margin:.15rem 0}
  .md-body strong{color:#fff;font-weight:700}
  .md-body h2,.md-body h3{color:#fff;font-weight:700;margin:.9rem 0 .35rem}
  .md-body h2{font-size:1.05rem}.md-body h3{font-size:1rem}
  .md-body hr{border:0;border-top:1px solid #374151;margin:.9rem 0}
</style>
<div id="plan-desc-modal" style="display:none"
     onclick="if(event.target===this)closePlanDesc()"
     class="fixed inset-x-0 top-24 bottom-0 z-50 flex justify-center items-stretch p-0 sm:px-4 sm:pb-4 bg-gray-900">
  <!-- ОДНА логика для всех (чистый CSS, без JS-позиционирования): top-24 (=
       высота шапки+«На главную», константа дизайна — одинакова на всех экранах)
       + bottom-0 → верх модалки ПОД «На главную», низ до края. Карточка по центру
       по ширине (max-w-lg на десктопе, во всю ширину на мобиле), на всю высоту
       (items-stretch). Шапка карточки shrink-0 (имя тарифа + ×) всегда видна,
       тело flex-1 min-h-0 overflow — скролл до конца. -->
  <div id="plan-desc-card" class="bg-gray-800 w-full sm:max-w-lg sm:rounded-2xl border-x-0 sm:border border-gray-700 shadow-2xl flex flex-col overflow-hidden">
    <div class="shrink-0 bg-gray-800 flex justify-between items-center gap-3 px-5 py-4 border-b border-gray-700">
      <h3 id="plan-desc-title" class="text-lg font-bold siha-grad"></h3>
      <button onclick="closePlanDesc()" aria-label="Закрыть" class="text-gray-400 hover:text-white text-3xl leading-none shrink-0">&times;</button>
    </div>
    <div id="plan-desc-body" class="md-body siha-scroll text-sm text-gray-300 px-5 py-4 flex-1 min-h-0 overflow-y-auto"
         style="-webkit-overflow-scrolling:touch;padding-bottom:calc(1rem + env(safe-area-inset-bottom))"></div>
  </div>
</div>
<script>
  const PLAN_DESC = __DESC_JSON__;
  // Мини-Markdown → HTML (описание тарифа пишут в Markdown в админке). Сначала
  // экранируем HTML, затем подставляем ТОЛЬКО свои теги → без XSS.
  function _mdEsc(s){return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
  function _mdInline(s){
    return s
      .replace(/\\*\\*([^*]+)\\*\\*/g,'<strong>$1</strong>')
      .replace(/__([^_]+)__/g,'<strong>$1</strong>')
      .replace(/(^|[^\\w])_([^_]+)_(?=[^\\w]|$)/g,'$1<em>$2</em>');
  }
  function mdToHtml(src){
    var lines = _mdEsc(src || '').split('\\n');
    var out = '', inList = false;
    function closeList(){ if(inList){ out += '</ul>'; inList = false; } }
    for (var i=0;i<lines.length;i++){
      var ln = lines[i].replace(/\\s+$/,'');
      var t = ln.trim();
      if (t === '' ){ closeList(); continue; }
      if (/^(---|\\*\\*\\*|___)$/.test(t)){ closeList(); out += '<hr>'; continue; }
      var h = t.match(/^(#{1,3})\\s+(.*)$/);
      if (h){ closeList(); var lv = h[1].length>=2?'h3':'h2'; out += '<'+lv+'>'+_mdInline(h[2])+'</'+lv+'>'; continue; }
      var li = t.match(/^[*\\-+]\\s+(.*)$/);
      if (li){ if(!inList){ out += '<ul>'; inList = true; } out += '<li>'+_mdInline(li[1])+'</li>'; continue; }
      closeList();
      out += '<p>'+_mdInline(t)+'</p>';
    }
    closeList();
    return out;
  }
  function showPlanDesc(id) {
    const d = PLAN_DESC[id]; if (d == null) return;
    // Прокрутка СТРАНИЦЫ наверх перед открытием: на Android в in-app браузере
    // Telegram position:fixed при прокрученной вниз странице смещается, и верх
    // модалки (шапка+начало описания) уезжает за экран. scrollTo(0,0) якорит
    // fixed-модалку к видимой области — тот же приём, что в _openPlanFromQuery
    // (deep-link из бота уже работал именно поэтому). Десктоп/мини-апп: страница
    // под полноэкранной модалкой скроллится незаметно — безвредно.
    try { window.scrollTo(0, 0); } catch(e){}
    document.getElementById('plan-desc-title').textContent = d.name || 'Описание тарифа';
    document.getElementById('plan-desc-body').innerHTML = mdToHtml(d.desc || '');
    var mo = document.getElementById('plan-desc-modal');
    mo.style.display = 'flex';
    document.body.style.overflow = 'hidden';
    document.getElementById('plan-desc-body').scrollTop = 0;
  }
  // Позиционирование — ЧИСТЫЙ CSS (классы top-24/bottom-0/sm:top-0/items-center).
  // JS ничего не двигает.
  function closePlanDesc() {
    document.getElementById('plan-desc-modal').style.display = 'none';
    document.body.style.overflow = '';
  }
  document.addEventListener('keydown', function(e){
    if (e.key === 'Escape') closePlanDesc();
  });
  // Deep-link из бота: /pricing?plan=<id> — авто-открыть описание нужного тарифа
  // (кнопка ℹ️ в боте ведёт сюда). Открываем ТОЧНО так же, как по клику
  // «Подробнее»: без scrollIntoView/smooth-скролла — он в Telegram-браузере
  // ломал fixed-модалку (карточка/шапка не отрисовывались). Скроллим страницу
  // наверх и показываем модалку.
  function _openPlanFromQuery(){
    try {
      var pid = new URLSearchParams(location.search).get('plan');
      if (pid && PLAN_DESC[pid]) { window.scrollTo(0, 0); showPlanDesc(pid); }
    } catch(e){}
  }
  if (document.readyState === 'loading')
    document.addEventListener('DOMContentLoaded', _openPlanFromQuery);
  else _openPlanFromQuery();
</script>
"""


# Разметка inline-кнопок бота из bot_messages: [[Текст|cmd:NAME]] /
# [[Текст|url:https://...]]. На сайте кнопок бота нет — вырезаем маркер целиком,
# иначе он протекал сырым текстом в /terms и /privacy (баг сен-2026).
# Совпадает с _INLINE_BTN_RE в bot/bot.py.
_BOT_BTN_RE = __import__("re").compile(r"\[\[[^|\]]+\|[^\]]+\]\]")


def _strip_bot_buttons(text: str) -> str:
    """Убирает [[label|cmd:...]]/[[label|url:...]] и схлопывает пустые строки,
    оставшиеся после выреза (та же чистка, что extract_inline_buttons в боте)."""
    import re as _re
    cleaned = _BOT_BTN_RE.sub("", text or "").strip()
    return _re.sub(r"\n{3,}", "\n\n", cleaned)


def _doc_html(text: str) -> str:
    """bot_messages хранятся в HTML с <b>/<i> — переводы строк превращаем в <br>.
    Разметку inline-кнопок бота ([[...|cmd:...]]) вырезаем — на сайте её не рендерим."""
    return _strip_bot_buttons(text).replace("\n", "<br>")

_LANDING_CSS = (
    "<style>"
    ".marquee{overflow:hidden;white-space:nowrap;-webkit-mask-image:linear-gradient("
    "90deg,transparent,#000 8%,#000 92%,transparent);mask-image:linear-gradient("
    "90deg,transparent,#000 8%,#000 92%,transparent)}"
    # «Маятник»: плавно влево, затем плавно обратно (alternate + ease-in-out) —
    # без мгновенного сброса/прыжка на любой ширине экрана.
    ".marquee__track{display:inline-block;will-change:transform;"
    "animation:marq 45s ease-in-out infinite alternate}"
    "@keyframes marq{from{transform:translateX(0)}to{transform:translateX(-50%)}}"
    ".reveal{opacity:0;transform:translateY(14px);transition:opacity .6s ease,transform .6s ease}"
    ".reveal.in{opacity:1;transform:none}"
    ".faq-a{max-height:0;overflow:hidden;transition:max-height .35s ease}"
    ".faq-item.open .faq-a{max-height:500px}"
    ".faq-item.open .faq-chev{transform:rotate(180deg)}.faq-chev{transition:transform .3s ease}"
    ".card-hover{transition:transform .25s ease,box-shadow .25s ease,border-color .25s ease}"
    ".card-hover:hover{transform:translateY(-4px);border-color:rgba(59,130,246,.5);"
    "box-shadow:0 12px 32px -12px rgba(59,130,246,.28)}"
    "@keyframes floaty{0%,100%{transform:translateY(0)}50%{transform:translateY(-8px)}}"
    ".floaty{animation:floaty 5s ease-in-out infinite}"
    "@media(prefers-reduced-motion:reduce){.marquee__track,.floaty{animation:none}"
    ".reveal{opacity:1;transform:none;transition:none}.card-hover:hover{transform:none}}"
    "</style>"
)

# Серверы в телефоне-макете hero: (флаг, название, пинг мин, пинг макс) — единый
# источник строк и JS «живого» пинга. ≥150 мс — жёлтым.
_HERO_SERVERS = (
    ("lv", "Латвия", 100, 115),
    ("nl", "Нидерланды", 116, 130),
    ("fr", "Франция", 110, 140),
    ("fi", "Финляндия", 95, 115),
    ("us", "США", 150, 190),
)


def _hero_server_rows(servers=_HERO_SERVERS) -> str:
    """Строки серверов телефона-макета (стартовый пинг — середина диапазона, JS
    потом подставит случайный из диапазона)."""
    rows = []
    for code, name, lo, hi in servers:
        color = "text-yellow-400" if hi >= 150 else "text-green-400"
        rows.append(
            '<div class="flex justify-between text-gray-400"><span class="inline-flex items-center gap-2">'
            f'{_flag_svg(code)} {name}</span><span id="ping-{code}" class="{color}">{(lo + hi) // 2} мс</span></div>')
    return "\n              ".join(rows)


def _hero_ping_js(servers=_HERO_SERVERS) -> str:
    """JS: случайный пинг из диапазона каждого сервера (те же id, что у строк)."""
    return "".join(f"set('ping-{code}',r({lo},{hi}));" for code, _n, lo, hi in servers)


_LANDING_JS = (
    "<script>"
    "document.querySelectorAll('.faq-q').forEach(function(q){"
    "q.addEventListener('click',function(){q.closest('.faq-item').classList.toggle('open');});});"
    "document.querySelectorAll('a[data-scroll]').forEach(function(a){"
    "a.addEventListener('click',function(e){var id=a.getAttribute('href');"
    "if(id&&id.charAt(0)==='#'){var t=document.querySelector(id);"
    "if(t){e.preventDefault();t.scrollIntoView({behavior:'smooth',block:'start'});closeNav();}}});});"
    "function toggleNav(){var n=document.getElementById('nav-mobile');if(n)n.classList.toggle('hidden');}"
    "function closeNav(){var n=document.getElementById('nav-mobile');if(n)n.classList.add('hidden');}"
    "try{var io=new IntersectionObserver(function(es){es.forEach(function(en){"
    "if(en.isIntersecting){en.target.classList.add('in');io.unobserve(en.target);}});},{threshold:.12});"
    "document.querySelectorAll('.reveal').forEach(function(el){io.observe(el);});}"
    "catch(e){document.querySelectorAll('.reveal').forEach(function(el){el.classList.add('in');});}"
    "(function(){function r(a,b){return Math.floor(Math.random()*(b-a+1))+a;}"
    "function set(id,v){var e=document.getElementById(id);if(e)e.textContent=v+' мс';}"
    + _hero_ping_js() + "})();"
    "</script>"
)

_LANDING_SHELL = """<!DOCTYPE html>
<html lang="ru">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{title_tag}</title>
    {favicon_links}
    {logo_css}
    {landing_css}
    {seo_head}
</head>
<body class="bg-gray-950 text-gray-100 antialiased">
    <div id="siha-ads-strip" class="hidden"></div>
    <header class="sticky top-0 z-40 bg-gray-950/85 backdrop-blur border-b border-gray-800">
        <div class="max-w-6xl mx-auto px-4 py-2 flex items-center justify-between gap-3">
            <a href="/" class="inline-flex items-center" aria-label="VPN Imperia — на главную">{logo_html}</a>
            <nav class="hidden md:flex items-center gap-6 text-sm text-gray-300">
                <a href="#how" data-scroll class="hover:text-white transition">Как начать</a>
                <a href="#apps" data-scroll class="hover:text-white transition">Приложения</a>
                <a href="#pricing" data-scroll class="hover:text-white transition">Тарифы</a>
                <a href="#faq" data-scroll class="hover:text-white transition">FAQ</a>
            </nav>
            <div class="flex items-center gap-2">
                <button onclick="openAuth('login')" class="inline-flex bg-gradient-to-r from-green-500 to-blue-600 hover:from-green-400 hover:to-blue-500 text-white text-sm font-semibold px-4 py-2 rounded-xl transition">Кабинет</button>
            </div>
        </div>
        <!-- Мобильная навигация: ссылки видны отдельной панелью под шапкой (не в
             «гамбургере»), горизонтальный скролл при нехватке ширины. На десктопе
             скрыта — там ссылки в основном nav (md:flex). -->
        <nav class="md:hidden border-t border-gray-800 px-4 py-2 flex items-center gap-5 text-sm text-gray-300 overflow-x-auto whitespace-nowrap">
            <a href="#how" data-scroll class="shrink-0 hover:text-white transition">Как начать</a>
            <a href="#apps" data-scroll class="shrink-0 hover:text-white transition">Приложения</a>
            <a href="#pricing" data-scroll class="shrink-0 hover:text-white transition">Тарифы</a>
            <a href="#faq" data-scroll class="shrink-0 hover:text-white transition">FAQ</a>
        </nav>
    </header>

    <main>
{sections}
    </main>

    <footer class="border-t border-gray-800 mt-4">
        <div class="max-w-6xl mx-auto px-4 py-8 text-sm text-gray-500 flex flex-col sm:flex-row flex-wrap gap-4 justify-between items-center">
            <span class="inline-flex items-center">{logo_footer_html}</span>
            <div class="flex flex-wrap gap-4 justify-center">
                <a href="/pricing" class="hover:text-gray-300">Тарифы</a>
                <a href="{support_url}" target="_blank" rel="noopener" class="text-cyan-400 hover:text-cyan-300"><i class="fa-solid fa-headset mr-1"></i>Поддержка</a>
                <span role="button" tabindex="0" onclick="copySupportEmail('{support_email}')" title="Нажмите, чтобы скопировать" style="user-select:all;cursor:pointer" class="hover:text-gray-300"><i class="fa-regular fa-envelope mr-1"></i>{support_email}</span>
            </div>
        </div>
    </footer>

    {auth_block}
    {landing_js}
    {support_js}
    {ads_script}
    {support_widget}
</body>
</html>"""


def _landing_app_cards() -> list[dict]:
    """Карточки приложений для лендинга из apps.json (ЕДИНЫЙ источник):
    {app_id, title, logo, groups, os}. groups = вложенные store-группы
    (store_groups), os — легаси плоский список {os,store}. Порядок — по первому
    появлению в os_layout. Fail-soft → []."""
    order: list[str] = []
    cards: dict[str, dict] = {}
    try:
        for os_name in ("iOS", "Android", "Windows"):
            for a in app_registry.os_layout(os_name):
                aid = a.get("app_id")
                if not aid:
                    continue
                if aid not in cards:
                    meta = app_registry.app_meta(aid) or {}
                    cards[aid] = {
                        "app_id": aid,
                        "title": a.get("title") or aid,
                        "logo": meta.get("logo") or "",
                        "groups": app_registry.store_groups(aid),
                        "os": [],
                    }
                    order.append(aid)
                cards[aid]["os"].append(
                    {"os": os_name, "store": app_registry.store_url(aid, os_name) or ""})
    except Exception as e:
        log.warning("landing app cards: %s", e)
        return []
    return [cards[a] for a in order]


def _tariff_price_label(plan: dict) -> str:
    def option(tier):
        rub, kop = divmod(tier.total_kopecks, 100)
        price = f"{rub},{kop:02}" if kop else str(rub)
        return f"{tier.device_limit} устр. — {price} ₽"

    return f"{plan['duration_days']} дн. · " + " / ".join(map(option, plan["tiers"]))


def _landing_sections_html(cfg: dict, plans: list, app_cards: list, bot_link: str) -> str:
    """Собирает HTML секций лендинга из редактируемого cfg + авто-данных
    (тарифы/приложения). Каждая секция рисуется только при visible!=False."""
    import html
    esc = html.escape
    vis = landing_store.section_visible
    parts: list[str] = []

    def icon(item, cls="text-3xl"):
        img = (item.get("image") or "").strip()
        if img:
            return f'<img src="{esc(img)}" alt="" class="w-10 h-10 object-contain mx-auto">'
        return f'<span class="{cls}">{esc(item.get("icon") or item.get("flag") or "•")}</span>'

    def head(sec, center=True):
        al = "text-center" if center else ""
        eyebrow = esc(sec.get("eyebrow") or "")
        title = esc(sec.get("title") or "")
        sub = esc(sec.get("subtitle") or "")
        h = f'<div class="{al} mb-10 reveal">'
        if eyebrow:
            h += f'<div class="text-xs font-bold uppercase tracking-widest text-blue-400 mb-2">{eyebrow}</div>'
        if title:
            h += f'<h2 class="text-2xl sm:text-3xl font-extrabold text-white">{title}</h2>'
        if sub:
            h += f'<p class="text-gray-400 mt-3 max-w-2xl {"mx-auto" if center else ""}">{sub}</p>'
        return h + '</div>'

    # ── HERO ──
    if vis(cfg, "hero"):
        h = cfg.get("hero", {})
        _one_pass = "".join(
            f'<span class="mx-6 text-gray-400"><i class="fa-solid fa-circle text-[5px] text-green-500 align-middle mr-6"></i>{esc(m)}</span>'
            for m in (h.get("marquee") or []))
        # Одна «половина» трека повторяется 4×, чтобы гарантированно быть шире
        # любого экрана — тогда сдвиг на −50% (в CSS) совпадает бесшовно, без
        # пустого хвоста и прыжка на новом цикле. track = _MARQ + _MARQ.
        marq = _one_pass * 4
        stats_html = ""
        if vis(cfg, "stats"):
            cells = "".join(
                f'<div><div class="text-2xl sm:text-3xl font-extrabold text-white">{esc(s.get("value") or "")}</div>'
                f'<div class="text-xs text-gray-400 mt-1">{esc(s.get("label") or "")}</div></div>'
                for s in (cfg.get("stats", {}).get("items") or []))
            stats_html = f'<div class="flex gap-8 mt-10">{cells}</div>'
        parts.append(f"""
    <section class="relative overflow-hidden">
      <div class="absolute -top-40 -left-40 w-96 h-96 bg-green-500/10 rounded-full blur-3xl"></div>
      <div class="absolute -bottom-40 -right-40 w-96 h-96 bg-blue-600/10 rounded-full blur-3xl"></div>
      <div class="max-w-6xl mx-auto px-4 pt-16 pb-14 grid md:grid-cols-2 gap-10 items-center relative">
        <div class="reveal">
          <div class="inline-flex items-center gap-2 text-xs font-semibold text-green-300 bg-green-500/10 border border-green-500/30 rounded-full px-3 py-1 mb-6"><span class="w-2 h-2 rounded-full bg-green-400"></span>{esc(h.get("eyebrow") or "")}</div>
          <h1 class="text-4xl sm:text-5xl font-extrabold leading-tight text-white">{esc(h.get("title_line1") or "")}<br><span class="text-transparent bg-clip-text bg-gradient-to-r from-green-400 to-blue-500">{esc(h.get("title_line2") or "")}</span></h1>
          <p class="text-gray-400 mt-5 text-lg max-w-lg">{esc(h.get("subtitle") or "")}</p>
          <div class="flex flex-wrap items-center gap-3 mt-8">
            <button onclick="openAuth('register')" class="bg-gradient-to-r from-green-500 to-blue-600 hover:from-green-400 hover:to-blue-500 text-white font-bold px-6 py-3.5 rounded-2xl transition shadow-lg shadow-blue-600/20">{esc(h.get("cta_primary") or "Подключиться")} <i class="fa-solid fa-arrow-right ml-1"></i></button>
            <a href="#how" data-scroll class="text-gray-200 hover:text-white font-semibold px-5 py-3.5 rounded-2xl border border-gray-700 hover:border-gray-500 transition">{esc(h.get("cta_secondary") or "Как это работает")}</a>
          </div>
          <a href="{esc(bot_link)}" class="inline-flex items-center gap-2 text-sm text-blue-400 hover:text-blue-300 mt-4"><i class="fa-brands fa-telegram"></i> Войти через Telegram</a>
          {stats_html}
        </div>
        <div class="reveal flex justify-center md:justify-end">
          <div class="floaty w-60 min-h-[440px] rounded-[2.2rem] border border-gray-700 bg-gray-900/80 p-4 pt-6 shadow-2xl flex flex-col">
            <div class="mx-auto w-16 h-1 rounded-full bg-gray-700 mb-5"></div>
            <div class="flex items-center justify-between text-xs text-gray-400 mb-6">{_brand.logo_html(30, variant="retract", layout="wide", delay=_brand.PHONE_DELAY_SEC)}<span class="inline-flex items-center gap-1 text-green-400"><span class="w-2 h-2 rounded-full bg-green-400"></span>Подключено</span></div>
            <div class="flex justify-center my-6">{_brand.icon_html(84, pulse=True)}</div>
            <div class="bg-gradient-to-r from-green-500 to-blue-600 text-white text-center font-semibold py-2.5 rounded-xl text-sm mb-5">Соединение защищено</div>
            <div class="space-y-2.5 text-xs mt-auto">
              {_hero_server_rows()}
            </div>
          </div>
        </div>
      </div>
      <div class="marquee border-y border-gray-800 bg-gray-900/40 py-3 text-sm font-medium"><div class="marquee__track">{marq}{marq}</div></div>
    </section>""")

    # ── STEPS ──
    if vis(cfg, "steps"):
        s = cfg.get("steps", {})
        cards = ""
        for i, it in enumerate(s.get("items") or [], 1):
            cards += f"""
        <div class="card-hover relative bg-gray-900 border border-gray-800 rounded-2xl p-6 reveal">
          <div class="absolute top-4 right-5 text-5xl font-extrabold text-gray-800 select-none">{i}</div>
          <div class="mb-4">{icon(it)}</div>
          <h3 class="font-bold text-white mb-2">{esc(it.get("title") or "")}</h3>
          <p class="text-sm text-gray-400">{esc(it.get("text") or "")}</p>
        </div>"""
        parts.append(f"""
    <section id="how" class="max-w-6xl mx-auto px-4 py-16">
      {head(s)}
      <div class="grid md:grid-cols-3 gap-4">{cards}</div>
    </section>""")

    # ── LOCATIONS ──
    if vis(cfg, "locations"):
        s = cfg.get("locations", {})
        chips = ""
        for it in (s.get("items") or []):
            online = (it.get("status") or "online") == "online"
            dot = "bg-green-400" if online else "bg-gray-500"
            chips += (f'<div class="card-hover inline-flex items-center gap-2 bg-gray-900 border border-gray-800 '
                      f'rounded-xl px-4 py-2.5 text-sm reveal"><span class="text-lg">{esc(it.get("flag") or "🏳️")}</span>'
                      f'<span class="text-gray-200">{esc(it.get("name") or "")}</span>'
                      f'<span class="w-1.5 h-1.5 rounded-full {dot}"></span></div>')
        parts.append(f"""
    <section id="locations" class="max-w-6xl mx-auto px-4 py-16">
      {head(s)}
      <div class="flex flex-wrap gap-3 justify-center">{chips}</div>
    </section>""")

    # ── RU SERVICES ──
    if vis(cfg, "ru_services"):
        s = cfg.get("ru_services", {})
        cards = ""
        for it in (s.get("items") or []):
            cards += (f'<div class="card-hover bg-gray-900 border border-gray-800 rounded-2xl p-5 text-center reveal">'
                      f'<div class="flex justify-center items-center h-10 mb-2">{icon(it, "text-3xl")}</div>'
                      f'<div class="text-sm font-semibold text-gray-200">{esc(it.get("name") or "")}</div>'
                      f'<div class="text-[11px] text-green-400 mt-1">✓ Работает</div></div>')
        parts.append(f"""
    <section class="max-w-6xl mx-auto px-4 py-16">
      {head(s)}
      <div class="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-6 gap-3">{cards}</div>
    </section>""")

    # ── FEATURES ──
    if vis(cfg, "features"):
        s = cfg.get("features", {})
        cards = ""
        for it in (s.get("items") or []):
            cards += f"""
        <div class="card-hover bg-gray-900 border border-gray-800 rounded-2xl p-6 reveal">
          <div class="inline-flex items-center justify-center w-12 h-12 rounded-xl bg-gradient-to-br from-green-500/20 to-blue-600/20 border border-gray-700 mb-4">{icon(it, "text-2xl")}</div>
          <h3 class="font-bold text-white mb-2">{esc(it.get("title") or "")}</h3>
          <p class="text-sm text-gray-400">{esc(it.get("text") or "")}</p>
        </div>"""
        parts.append(f"""
    <section class="max-w-6xl mx-auto px-4 py-16">
      {head(s)}
      <div class="grid md:grid-cols-3 gap-4">{cards}</div>
    </section>""")

    # ── APPS ──
    # Редактируемые карточки (cfg.apps.items: логотип + название + ссылки на
    # магазины). Если items не заданы — фолбэк на авто-набор из apps.json.
    if vis(cfg, "apps"):
        s = cfg.get("apps", {})
        items = s.get("items")
        cards = ""

        def _store_btn(url, ic, label):
            u = (url or "").strip()
            if not u:
                return ""
            return (f'<a href="{esc(u)}" target="_blank" rel="noopener" '
                    f'class="flex items-center justify-center gap-2 bg-gray-950/60 border border-gray-800 '
                    f'hover:border-blue-500/50 rounded-xl px-3 py-2 text-sm text-gray-200 transition">'
                    f'<i class="fa-brands {ic} text-gray-400"></i>{esc(label)}</a>')

        def _store_btn_icon(url, icon, label):
            u = (url or "").strip()
            if not u:
                return ""
            return (f'<a href="{esc(u)}" target="_blank" rel="noopener" '
                    f'class="flex items-center gap-2.5 bg-gray-950/60 border border-gray-800 '
                    f'hover:border-blue-500/50 rounded-xl px-4 py-2.5 text-sm text-gray-200 transition no-underline">'
                    f'<i class="{esc(icon or "fa-solid fa-download")} w-5 text-center text-gray-400"></i>'
                    f'<span>{esc(label)}</span></a>')

        def _btns_from_groups(groups):
            # Реальные бренд-иконки (App Store/Google Play/Windows) + вложенность
            # через нативный <details> (без JS): группа с 1 вариантом → прямая
            # кнопка; с >1 (iOS/Mac → App Store|dmg, Android → Google Play|APK) →
            # раскрывающееся подменю.
            out = ""
            for g in (groups or []):
                opts = g.get("options") or []
                gicon = g.get("icon") or "fa-solid fa-download"
                glabel = g.get("label") or ""
                if len(opts) == 1:
                    out += _store_btn_icon(opts[0]["url"], gicon, glabel)
                elif opts:
                    sub = "".join(_store_btn_icon(o["url"], o.get("icon"), o["label"]) for o in opts)
                    out += (f'<details class="bg-gray-950/40 border border-gray-800 rounded-xl overflow-hidden">'
                            f'<summary class="flex items-center gap-2.5 px-4 py-2.5 text-sm text-gray-200 '
                            f'cursor-pointer select-none" style="list-style:none">'
                            f'<i class="{esc(gicon)} w-5 text-center text-gray-400"></i>'
                            f'<span class="flex-1">{esc(glabel)}</span>'
                            f'<i class="fa-solid fa-chevron-down text-xs text-gray-500"></i></summary>'
                            f'<div class="flex flex-col gap-1.5 px-2 pb-2">{sub}</div></details>')
            return out

        def _logo_html(logo, title):
            logo = (logo or "").strip()
            if logo:
                return (f'<img src="{esc(logo)}" alt="" class="w-11 h-11 rounded-xl '
                        f'object-contain bg-gray-950/50 border border-gray-700 p-1">')
            return (f'<div class="w-11 h-11 rounded-xl bg-gradient-to-br from-green-500/20 '
                    f'to-blue-600/20 border border-gray-700 flex items-center justify-center '
                    f'font-bold text-white">{esc((title or "?")[:1])}</div>')

        if isinstance(items, list) and items:
            for it in items:
                # app_id задан → ссылки из apps.json (единый источник, всегда).
                # Без него — сопоставляем по НАЗВАНИЮ (INCY/HAPP/v2RayTun), но
                # берём registry ТОЛЬКО если там реально есть ссылки; иначе —
                # легаси ручные ссылки карточки (обратная совместимость).
                aid_explicit = (it.get("app_id") or "").strip()
                aid = aid_explicit or (app_registry.app_id_by_title(it.get("title")) or "")
                meta = app_registry.app_meta(aid) if aid else None
                reg_groups = app_registry.store_groups(aid) if meta else []
                use_registry = bool(meta) and (bool(aid_explicit) or bool(reg_groups))
                if not use_registry:
                    meta = None     # title/logo — из карточки, не из реестра
                title = it.get("title") or (meta.get("title") if meta else "") or ""
                logo = (it.get("image") or "").strip() or (meta.get("logo") if meta else "") or ""
                if use_registry:
                    btns = _btns_from_groups(reg_groups)
                else:
                    btns = (_store_btn(it.get("link_ios"), "fa-apple", "App Store (iOS / Mac)")
                            + _store_btn(it.get("link_android"), "fa-google-play", "Google Play")
                            + _store_btn(it.get("link_apk"), "fa-android", "Скачать APK")
                            + _store_btn(it.get("link_win"), "fa-windows", "Windows"))
                btns_html = f'<div class="grid gap-2 mt-4">{btns}</div>' if btns else ""
                cards += f"""
        <div class="card-hover bg-gray-900 border border-gray-800 rounded-2xl p-6 reveal">
          <div class="flex items-center gap-3">{_logo_html(logo, title)}
          <div><div class="font-bold text-white">{esc(title)}</div><div class="text-xs text-gray-400">{esc(it.get("text") or "Клиент VPN")}</div></div></div>
          {btns_html}
        </div>"""
        else:
            for a in app_cards:
                btns = _btns_from_groups(a.get("groups"))
                btns_html = (f'<div class="grid gap-2 mt-4">{btns}</div>' if btns else
                             '<div class="text-xs text-gray-500 mt-4">Доступно в приложении</div>')
                cards += f"""
        <div class="card-hover bg-gray-900 border border-gray-800 rounded-2xl p-6 reveal">
          <div class="flex items-center gap-3">{_logo_html(a.get("logo"), a.get("title"))}
          <div><div class="font-bold text-white">{esc(a.get("title") or "")}</div><div class="text-xs text-gray-400">Клиент VPN</div></div></div>
          {btns_html}
        </div>"""
        if not cards:
            cards = '<p class="text-gray-500 text-center col-span-2">Список приложений появится позже.</p>'
        parts.append(f"""
    <section id="apps" class="max-w-6xl mx-auto px-4 py-16">
      {head(s)}
      <div class="grid md:grid-cols-2 gap-4">{cards}</div>
    </section>""")

    # ── PRICING ──
    # Редактируемые карточки (cfg.pricing.items): для каждой выбирается тариф
    # (plan_id → цена из БД) + свои бейдж/название/описание/фичи/выделение.
    # Если items не заданы — фолбэк: показываем все публичные тарифы.
    if vis(cfg, "pricing"):
        s = cfg.get("pricing", {})
        plans_by_id = {int(p["id"]): p for p in plans}

        def _pricing_card(*, badge, price, title, desc, features, highlight):
            border = ("border-blue-500 ring-1 ring-blue-500/40" if highlight
                      else "border-gray-800")
            feats = ""
            for fx in (features or []):
                fx = (fx or "").strip()
                if fx:
                    feats += (f'<li class="flex items-start gap-2 text-sm text-gray-300">'
                              f'<i class="fa-solid fa-check text-green-400 mt-0.5"></i>{esc(fx)}</li>')
            feats_html = f'<ul class="space-y-2 mt-4 mb-6 flex-1">{feats}</ul>' if feats else '<div class="flex-1"></div>'
            badge_html = (f'<div class="text-xs font-bold uppercase tracking-widest text-blue-400 mb-2">{esc(badge)}</div>'
                          if badge else "")
            desc_html = f'<p class="text-sm text-gray-400 mt-1">{esc(desc)}</p>' if desc else ""
            return f"""
        <div class="card-hover bg-gray-900 border {border} rounded-2xl p-6 flex flex-col reveal">
          {badge_html}
          <div class="text-3xl font-extrabold text-white">{esc(price)}</div>
          <div class="font-semibold text-gray-200 mt-1">{esc(title)}</div>
          {desc_html}
          {feats_html}
          <button onclick="openAuth('register')" class="w-full bg-gradient-to-r from-green-500 to-blue-600 hover:from-green-400 hover:to-blue-500 text-white font-bold py-3 rounded-xl transition">Оформить</button>
        </div>"""

        items = s.get("items")
        cards = ""
        if isinstance(items, list) and items:
            for it in items:
                try:
                    pid = int(it.get("plan_id"))
                except (TypeError, ValueError):
                    continue
                p = plans_by_id.get(pid)
                if not p:
                    continue          # тариф не найден/выключен → карточку пропускаем
                cards += _pricing_card(
                    badge=it.get("badge") or "",
                    price=_tariff_price_label(p),
                    title=(it.get("title") or p.get("name") or ""),
                    desc=(it.get("description") or p.get("description") or ""),
                    features=it.get("features") or [],
                    highlight=bool(it.get("highlight")))
        else:
            for p in plans:
                cards += _pricing_card(
                    badge=p.get("name") or "", price=_tariff_price_label(p),
                    title=p.get("name") or "", desc=p.get("description") or "",
                    features=[], highlight=False)
        if not cards:
            cards = '<p class="text-gray-500 text-center col-span-3">Тарифы скоро появятся.</p>'
        parts.append(f"""
    <section id="pricing" class="max-w-6xl mx-auto px-4 py-16">
      {head(s)}
      <div class="grid sm:grid-cols-2 lg:grid-cols-3 gap-4">{cards}</div>
    </section>""")

    # ── FAQ ──
    if vis(cfg, "faq"):
        s = cfg.get("faq", {})
        items = ""
        for it in (s.get("items") or []):
            items += f"""
        <div class="faq-item bg-gray-900 border border-gray-800 rounded-2xl overflow-hidden reveal">
          <button class="faq-q w-full flex items-center justify-between gap-4 text-left px-5 py-4 hover:bg-gray-800/50 transition">
            <span class="font-semibold text-gray-100">{esc(it.get("q") or "")}</span>
            <i class="fa-solid fa-chevron-down faq-chev text-gray-500 flex-shrink-0"></i>
          </button>
          <div class="faq-a"><p class="px-5 pb-4 text-sm text-gray-400">{esc(it.get("a") or "")}</p></div>
        </div>"""
        parts.append(f"""
    <section id="faq" class="max-w-3xl mx-auto px-4 py-16">
      {head(s)}
      <div class="space-y-3">{items}</div>
    </section>""")

    return "".join(parts)


@app.get("/", response_class=HTMLResponse)
async def landing(request: Request):
    bot_link = config.BOT_URL
    cfg = landing_store.load()
    async with app.state.db.acquire() as conn:
        _plans = await subscriptions.catalogue(conn)
    app_cards = _landing_app_cards()
    sections_html = _landing_sections_html(cfg, _plans, app_cards, bot_link)
    auth_block = """
    <dialog id="login-preview">
      <h2>Личный кабинет</h2>
      <p>Вход на сайте появится после обновления кабинета.</p>
      <form method="dialog"><button>Закрыть</button></form>
    </dialog>
    <script>function openAuth(){document.getElementById('login-preview').showModal()}</script>
    """
    page = _LANDING_SHELL.format(
        title_tag="VPN Imperia — личный кабинет",
        favicon_links=_FAVICON_LINKS, logo_css=_LOGO_STYLE,
        landing_css=_LANDING_CSS, seo_head=_landing_seo_head(),
        logo_html=_brand.header_logo_html(),
        logo_footer_html=_brand.logo_html(40, animated=False), bot_link=bot_link,
        sections=sections_html, auth_block=auth_block,
        support_url=config.SUPPORT_URL, support_email=config.SUPPORT_EMAIL,
        support_js=_SUPPORT_EMAIL_JS, ads_script="",
        landing_js=_LANDING_JS,
        support_widget="",
    )
    return HTMLResponse(page)


def _brand_file_response(name: str, request: Request | None = None):
    """Отдать ассет бренда (белый список core/brand.ASSETS) или 404. С актуальным
    ?v= — кэш навсегда (immutable), иначе сутки."""
    path = _brand.asset_path(name)
    if path is None:
        return Response(status_code=404)
    v = request.query_params.get("v") if request is not None else None
    return FileResponse(path, media_type=_brand.ASSETS[name],
                        headers=_brand.cache_headers(name, v))


@app.get("/api/brand/{name}")
async def brand_asset(name: str, request: Request):
    """Картинки бренда (лого-слои, щит VS, фавиконы). Под /api/ — этот префикс
    проксируют и edge-домены ЛК, так что лого/фавикон видны и через них."""
    return _brand_file_response(name, request)


@app.get("/favicon.ico")
async def favicon_ico():
    """Корневой фавикон (браузер просит его сам; так фавикон есть и у админки)."""
    return _brand_file_response("favicon.ico")
@app.get("/pricing", response_class=HTMLResponse)
async def page_pricing(request: Request):
    import html as _html
    async with app.state.db.acquire() as conn:
        plans = await subscriptions.catalogue(conn)
    desc_map: dict[str, dict] = {}
    row_list = []
    if plans:
        for p in plans:
            price_label = _tariff_price_label(p)
            desc = (p.get("description") or "").strip()
            if desc:
                # Ключ = plan_id (не позиционный индекс): позволяет deep-link
                # из бота `/pricing?plan=<id>` авто-открыть нужное описание.
                pid = str(p["id"])
                desc_map[pid] = {"name": p["name"], "desc": desc}
                desc_cell = (
                    f'<button onclick="showPlanDesc(\'{pid}\')" id="plan-row-{pid}" '
                    f'class="text-blue-400 hover:underline text-sm">Подробнее</button>')
            else:
                desc_cell = '<span class="text-gray-500">—</span>'
            row_list.append(
                f'<tr class="border-t border-gray-700">'
                f'<td class="px-4 py-3 font-semibold whitespace-nowrap">{_html.escape(p["name"])}</td>'
                f'<td class="px-4 py-3 whitespace-nowrap">{price_label}</td>'
                f'<td class="px-4 py-3">{desc_cell}</td>'
                f'</tr>'
            )
        rows_html = "".join(row_list)
    else:
        rows_html = '<tr><td colspan="3">Тарифы скоро появятся.</td></tr>'
    body = f"""
        <p class="mb-6">Указана полная стоимость за выбранный срок и количество устройств.</p>
        <div class="overflow-x-auto bg-gray-800 rounded-2xl border border-gray-700">
            <table class="min-w-full text-sm">
                <thead class="bg-gray-700 text-gray-200">
                    <tr>
                        <th class="px-4 py-3 text-left">Тариф</th>
                        <th class="px-4 py-3 text-left">Цена</th>
                        <th class="px-4 py-3 text-left">Описание</th>
                    </tr>
                </thead>
                <tbody>
                    {rows_html}
                </tbody>
            </table>
        </div>
    """ + _PRICING_DESC_MODAL.replace("__DESC_JSON__", json.dumps(desc_map, ensure_ascii=False).replace("<", "\\u003c"))
    return HTMLResponse(_doc_page(title="Тарифы", body=body))

if __name__ == "__main__":
    uvicorn.run("api.web:app", host=config.WEB_HOST, port=config.WEB_PORT, reload=False)
