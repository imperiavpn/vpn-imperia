"""Единая точка конфигурации. Все значения читаются из .env."""

import os
import sys
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
# .env лежит в корне Python-компонента siha-billing/ (config.py — в подпакете
# core/, поэтому поднимаемся на уровень выше: core/ → siha-billing/). После
# monorepo-переезда весь Python в siha-billing/, и это НЕ корень репозитория:
# реальный путь на проде — /opt/vpn_billing/backend/siha-billing/.env
# (рядом venv/ и business_settings.json). В prod секреты идут через
# systemd-creds — .env остаётся только для несекретных env-переменных
# и dev-локалки.
REPO_ROOT = BASE_DIR.parent
load_dotenv(REPO_ROOT / ".env")

# Необязательный оверлей `.env.audit` рядом с `.env` — ИЗОЛЯЦИЯ окружения:
# ветку с фиксами можно поднять на отдельной БД/Redis и с другими флагами, НЕ
# правя рабочий `.env`, от которого зависит main. Файла нет (дефолт) →
# поведение ровно как раньше. override=True: оверлей перебивает `.env`.
_AUDIT_ENV = REPO_ROOT / ".env.audit"
if _AUDIT_ENV.is_file():
    load_dotenv(_AUDIT_ENV, override=True)

# Бизнес-настройки (бонусы/лимиты/URL'ы) — редактируются через админку
# в отдельном JSON, приоритет над .env. Если файла нет — все _bs.get_*
# возвращают default = env-переменная, поведение как раньше.
# См. core/business_settings.py.
from core import business_settings as _bs  # noqa: E402


def _env(name: str, default: str | None = None) -> str | None:
    val = os.getenv(name, default)
    return val.strip() if isinstance(val, str) else val


def _secret(name: str, default: str | None = None) -> str | None:
    """Sprint 5.B: читает чувствительный секрет из systemd-credentials
    (если задано CREDENTIALS_DIRECTORY) или из .env. systemd-credentials —
    шифрованные файлы на диске, расшифровываются systemd при старте юнита
    и инжектятся как файлы в /run/credentials/<unit>/<name>. Если бэкап
    .env утечёт — секрет в нём только cipher (или вообще отсутствует
    если полностью на creds).

    Workflow на сервере:
      1. systemd-creds setup    # генерит host key (один раз)
      2. systemd-creds encrypt --name=BOT_TOKEN - /etc/credstore.encrypted/BOT_TOKEN <<< 'real_token'
      3. В sihabot.service:
           LoadCredentialEncrypted=BOT_TOKEN:/etc/credstore.encrypted/BOT_TOKEN
      4. systemctl daemon-reload && systemctl restart sihabot
      5. Удалить BOT_TOKEN из .env

    Совместимость: если CREDENTIALS_DIRECTORY не задана (dev / процесс
    запущен не через systemd) — falls back на _env(name). Так что dev'у
    ничего менять не нужно.
    """
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if cred_dir:
        path = os.path.join(cred_dir, name)
        try:
            with open(path, encoding="utf-8") as f:
                return f.read().strip()
        except FileNotFoundError:
            pass  # для этого секрета creds не настроены — пробуем env
        except Exception as e:
            print(f"[config] _secret({name}): не смог прочитать creds: {e}", file=sys.stderr)
    return _env(name, default)


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError as e:
        raise OSError(f"{name} должен быть числом, получено: {raw!r}") from e


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError as e:
        raise OSError(f"{name} должен быть числом, получено: {raw!r}") from e


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on", "y")


# ──────────── Логирование ────────────
LOG_LEVEL = (_env("LOG_LEVEL", "INFO") or "INFO").upper()

# httpx на INFO пишет "HTTP Request: METHOD URL ..." на каждый запрос.
# У нас это тысячи вызовов в час (traffic_collector, notify_*, xray_api,
# payments) — забивает journal и мешает читать полезные логи. Ставим
# WARNING сразу при импорте config, чтобы basicConfig() в bootstrap
# каждого entry-point не сбросил обратно (setLevel на конкретный логгер
# приоритетнее root-уровня). См. core/log_setup.py.
import logging as _logging  # noqa: E402
_logging.getLogger("httpx").setLevel(_logging.WARNING)
_logging.getLogger("httpcore").setLevel(_logging.WARNING)

# ──────────── Домен ────────────
# Sprint 1.D.4: используется nginx, Grafana, vmalert. Sprint 2.C.3: проверка
# Origin на admin POST. Пустой = Origin-check выключен (dev режим).
MAIN_DOMAIN = _env("MAIN_DOMAIN", "")

# ──────────── Админ-панель ────────────
ADMIN_PASSWORD = _secret("ADMIN_PASSWORD")
# Sprint 2.C.1: bcrypt-хеш ADMIN_PASSWORD'а — предпочтительный способ.
# Если задан, ADMIN_PASSWORD игнорируется. Сгенерировать:
#   python -c "import bcrypt; print(bcrypt.hashpw(b'pwd', bcrypt.gensalt(12)).decode())"
ADMIN_PASSWORD_HASH = _secret("ADMIN_PASSWORD_HASH")
ADMIN_SECRET = _secret("ADMIN_SECRET")
# Sprint 1.D.4: email-2FA для логина из подсети (tier=1). Используется в
# admin_panel.py когда nginx передаёт X-Admin-Tier=1. Для tier=2 (whitelist IPs)
# код не отправляется.
ADMIN_EMAIL = _env("ADMIN_EMAIL")

# Sprint 1.B: Fernet-ключ для шифрования servers.password / api_token в БД.
# Если не задан — модуль crypto.py работает в pass-through (как раньше).
# Генерация: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
SERVERS_FERNET_KEY = _secret("SERVERS_FERNET_KEY")

# ──────────── M4: SSH-оркестрация нод (core/node_ssh.py) ────────────
# Бэкенд ходит на ноды по SSH через forced-command обёртку node-agent.sh (там,
# где 3x-ui API не может: NAT/сокеты/инбаунды). Фича за флагом — по умолчанию ВЫКЛ
# (инвариант «без флага ничего не меняется»). ⚠️ NODE_SSH_ENABLED — HOT-reload
# (business_settings, см. _HOT_KEYS), НЕ объявляй его тут статиком `_env_bool` (затенил бы
# hot-ключ → правка из админки игнорилась бы; feature-гейт `*_ENABLED` живёт в
# business_settings, а не .env — боевой кейс ноя-2026: egress «NODE_SSH_ENABLED=false»
# при true в файле).
NODE_SSH_PORT = _env_int("NODE_SSH_PORT", 1922)      # sshd-порт флота
NODE_SSH_USER = _env("NODE_SSH_USER", "root")
NODE_SSH_TIMEOUT = _env_int("NODE_SSH_TIMEOUT", 60)  # сек на операцию (connect+команда)
# CONNECT+негоциация отдельно и КОРОТКО: фильтрованный/недоступный sshd-порт ноды иначе
# висит весь NODE_SSH_TIMEOUT (60с) → admin-эндпоинт дольше nginx proxy_read_timeout →
# клиент видит HTML-504 вместо JSON-ошибки (боевой кейс egress-back ноя-2026). 12с хватает
# на реальную ноду; выполнение команды по-прежнему до NODE_SSH_TIMEOUT.
NODE_SSH_CONNECT_TIMEOUT = _env_int("NODE_SSH_CONNECT_TIMEOUT", 12)
# Ретрай транзиентных отказов SSH-СОЕДИНЕНИЯ (ConnectionRefused/Reset/timeout): нода на
# секунды огрызается (напр. `systemctl restart x-ui`, который origin-add-exit/relink/
# finalize делают на origin — грузит мелкий VPS, sshd/socket-активация на секунды не
# принимает connect → refused). Боевые баги: link_origin падал на 3-м exit'е, а финальный
# `restart-xui` при relink после замены ноды — `ConnectionRefusedError [Errno 111]` уже на
# ~12с-окне из 4 попыток. Подняли до 6 (окно ~30с: 2+4+6+8+10) — мелкий origin успевает
# подняться после рестарта xray. Backoff линейный; дохлая нода падает дольше (ок для
# провижна, не hot-path). Мало — поднять ещё через .env NODE_SSH_RETRIES/_BACKOFF_MS.
NODE_SSH_RETRIES = _env_int("NODE_SSH_RETRIES", 6)           # всего попыток (5 ретраев: 2+4+6+8+10с)
NODE_SSH_RETRY_BACKOFF_MS = _env_int("NODE_SSH_RETRY_BACKOFF_MS", 2000)  # база backoff'а
# путь к known_hosts для проверки host-key; None → без проверки (см. docs, TODO pin)
NODE_SSH_KNOWN_HOSTS = _env("NODE_SSH_KNOWN_HOSTS") or None
# (Node-front фолбэк удалён: мастер ходит на ноду только ПРЯМО, панель-over-443 отдельно.)
# «БЕК» (egress): «Привязать бек» на карточке exit-ноды поднимает IPIP-туннель на ОБОИХ
# концах по SSH (бек: egress-gw = MASQUERADE+ufw-lockdown; exit: egress-via = connmark+
# policy-route) — интернет-трафик клиентов выходит через IP бека. Деф. False: пока не
# включено, кнопка только планирует (dry-run), живьём не трогает ноды.
# ⚠️ EGRESS_BACK_ENABLED / EGRESS_VIA_EXIT_ENABLED — HOT-reload (business_settings), заданы
# ТОЛЬКО в _HOT_KEYS (с .env-фолбэком). НЕ объявляй их тут статическим `_env_bool`: PEP 562
# module __getattr__ зовётся лишь когда обычный lookup НЕ нашёл имя, поэтому статический
# атрибут ЗАТЕНИЛ БЫ hot-ключ, и значение из JSON игнорилось бы (боевой баг ноя-2026:
# via_exit=false при EGRESS_VIA_EXIT_ENABLED:true в файле → мастер лез egress-gw на бек напрямую).
# EGRESS_VIA_EXIT_ENABLED: бек-сторону (egress-gw) настраивает НЕ мастер напрямую (IP бека
# заблокирован в обе стороны), а ЕГО exit: мастер→exit→(egress-ключ)→бек (`egress-setup-bek`).
# Путь master-nginx сниппета с real_ip нод (автосинк, см. MASTER_REAL_IP_AUTOSYNC_ENABLED).
# Должен подключаться в http{} базового nginx (стандартный include conf.d/*.conf).
MASTER_REAL_IP_CONF_PATH = _env("MASTER_REAL_IP_CONF_PATH", "/etc/nginx/conf.d/00-real-ip-nodes.conf")
# ── Telegram-разблокировка IP для входа в админку (stores/admin_unlock) ──
# Владелец из любого места шлёт /unlock VPN-боту → одноразовая ссылка → открывает её
# с нужного устройства → его IP временно в geo-include whitelist. Файрвол /admin НЕ
# снимаем. ⚠️ ACCESS-CONTROL → ТОЛЬКО .env (как ADMIN_WHITELIST_*): не в админке/
# business_settings, иначе скомпрометированная админ-сессия разблокирует себя.
ADMIN_UNLOCK_ENABLED = _env_bool("ADMIN_UNLOCK_ENABLED", False)
ADMIN_UNLOCK_TG_IDS = _env("ADMIN_UNLOCK_TG_IDS", "") or ""   # csv TG user id — кому можно /unlock
ADMIN_UNLOCK_TTL_HOURS = _env_int("ADMIN_UNLOCK_TTL_HOURS", 12)       # сколько IP остаётся разблокирован
ADMIN_UNLOCK_TOKEN_TTL_MIN = _env_int("ADMIN_UNLOCK_TOKEN_TTL_MIN", 10)  # жизнь одноразовой ссылки
ADMIN_UNLOCK_TIER = _env_int("ADMIN_UNLOCK_TIER", 2)         # 2 = сразу пароль; 1 = +email-код
# include-файл для geo $sihavpn_access_tier (бэкенд пишет, nginx читает). Создать пустым
# ДО добавления include в geo-блок (рунбук admin-ip-unlock.md).
ADMIN_UNLOCK_CONF_PATH = _env("ADMIN_UNLOCK_CONF_PATH", "/etc/nginx/conf.d/admin-dynamic-allow.inc")
# ── Откат бэкенда ИЗ АДМИНКИ (api/admin/edge_domains + stores/deploy_ops) ──
# Одна кнопка «Откатить» + повторный ввод пароля → запуск scripts/ops/rollback.sh
# детачем (systemd-run). ⚠️ РАЗРУШИТЕЛЬНЫЙ гейт (рестарт прода, checkout старого
# кода) → ВКЛючение ТОЛЬКО через .env + осознанный рестарт sihaadmin, НЕ из
# business_settings (как AUTO_DELETE_*_ENABLED/CLEANUP_ENABLED). Деф. False:
# включить, когда механизм проверен; SSH-откат (rollback.sh) работает всегда.
ADMIN_ROLLBACK_ENABLED = _env_bool("ADMIN_ROLLBACK_ENABLED", False)
# Сколько последних версий (prod-ok тегов) показывать для отката (+ все ⭐).
ADMIN_ROLLBACK_KEEP = _env_int("ADMIN_ROLLBACK_KEEP", 5)
NODE_SSH_KEY = _secret("NODE_SSH_KEY")               # приватный ключ бэкенда (PEM), credstore
# EGRESS-ключ (мастер→exit→бек) НЕ хранится отдельным секретом — ДЕРИВИТСЯ из SERVERS_FERNET_KEY
# (stores/egress_key.py, HKDF): один детерминированный ed25519 на сеть, нового credstore-ключа
# и CLI-генерации НЕ нужно. Показ публичного/строки для бека — в админке.
# M3 (stores/node_orchestrator.py, make_exit): ОБЩИЙ клиентский UUID Vision-релея
# на все ноды (безопасно — :10443 открыт только трафику от origin-IP через DNAT).
# Выставить = уже используемому bridge-UUID, иначе уже-настроенный exit не совпадёт.
# Де-факто VLESS-креденшл → credstore (по чек-листу CLAUDE.md), не бизнес-настройка.
NODE_BRIDGE_UUID = _secret("NODE_BRIDGE_UUID")
NODE_VISION_PORT = _env_int("NODE_VISION_PORT", 10443)  # порт Vision-инбаунда на exit
# M4 (link_origin): база локальных портов from-cdn инбаундов на origin — по одному
# на exit (base+индекс), за nginx. Дефолт 8010 (штатный мост-порт 8003 не трогаем).
NODE_ORIGIN_INBOUND_BASE_PORT = _env_int("NODE_ORIGIN_INBOUND_BASE_PORT", 8010)
# M4: маркеры (подстроки в remark), по которым inbound считается МОСТОВЫМ
# Vision-релеем (тоннель origin→exit) и НЕ отдаётся клиентам в /sub. Исключаем ПО
# ИМЕНИ, а не по протоколу (vless+tcp+tls) — чтобы будущий клиентский vless+tcp+tls
# inbound случайно не спрятать. Обе конвенции: make_exit ставит `from-origin-vision`,
# ручной релей на P2G — `origin-exit`. Comma-sep, case-insensitive contains.
NODE_BRIDGE_INBOUND_MARKERS = _env("NODE_BRIDGE_INBOUND_MARKERS",
                                   "from-origin-vision,origin-exit")
# M5 (api/admin/servers.py::api_server_provision) — бюджеты времени провижн-роута,
# чтобы модалка «три точки» НИКОГДА не висела бесконечно.
# NODE_AUDIT_TIMEOUT — предел на ВТОРИЧНУЮ запись аудита в конце роута (она идёт в
# отдельный admin-пул app.state.db): при зависании acquire/INSERT (лок таблицы
# audit_log от sihacleanup-retention / исчерпание пула) ответ юзеру НЕ должен ждать —
# best-effort, дальше log.warning. NODE_PROVISION_TIMEOUT — общий предохранитель на
# весь handler (make_exit/link_origin + аудит): ответ ВСЕГДА приходит ≤ этого;
# операции идемпотентны, повтор безопасен.
NODE_AUDIT_TIMEOUT = _env_int("NODE_AUDIT_TIMEOUT", 5)
NODE_PROVISION_TIMEOUT = _env_int("NODE_PROVISION_TIMEOUT", 150)
# NODE_BULK_PER_NODE_TIMEOUT — пер-НОДА предел в МАССОВЫХ операциях (panel-proxy-all и
# т.п.), где ноды гоняются ПАРАЛЛЕЛЬНО: должен быть КОРОЧЕ таймаута обратного прокси
# (nginx proxy_read_timeout, деф. 60с), иначе зависшая/недоступная нода тянет весь
# запрос за NODE_PROVISION_TIMEOUT(150с) → прокси отдаёт HTML-504 → фронт «Unexpected
# token '<'». Живая нода отвечает <10с, так что 20с хватает ей и быстро валит мёртвую.
NODE_BULK_PER_NODE_TIMEOUT = _env_int("NODE_BULK_PER_NODE_TIMEOUT", 20)
# make_exit → add_bridge_client резолвит Vision-инбаунд по порту через panel API СРАЗУ
# после `create-inbound` (тот рестартит x-ui) → панель за nginx ~секунды отдаёт 502/
# пустой список, хотя inbound уже в БД. Ретраим fetch, пока не появится (переждать окно
# рестарта; иначе первый прогон на свежей ноде ловит гонку → «не найден на панели»).
NODE_PANEL_READY_TRIES = _env_int("NODE_PANEL_READY_TRIES", 8)
NODE_PANEL_READY_DELAY_MS = _env_int("NODE_PANEL_READY_DELAY_MS", 1500)

# Keep-alive пула соединений к панелям нод (http_client singleton). httpx-дефолт
# keepalive_expiry=5с → idle-соединение к панели умирает за 5с, а реальные /sub
# одного устройства приходят раз в минуты → КАЖДЫЙ запрос платит свежий TCP+TLS
# handshake к дальней ноде (на лоссовом RU→US/FI пути это и есть ConnectTimeout).
# 30с переживает паузу между запросами в одном веере (fan-out по нодам) и быстрые
# провижн-пачки (add_device/rotate ~7 вызовов), при этом НЕ превышает типичный
# nginx keepalive_timeout ноды (60-75с). НЕ hot (singleton создаётся на старте).
XRAY_KEEPALIVE_EXPIRY_SEC = _env_int("XRAY_KEEPALIVE_EXPIRY_SEC", 30)

# ──────── panel-over-443: доступ мастера к панели ноды через её nginx на 443 ────────
# Прямой путь мастер→панель идёт на ОТДЕЛЬНЫЙ порт ноды (server.port, не 443) по
# публичному интернету — на дальних нодах (US/FI из РФ) этот порт фильтруется/теряет
# пакеты → ConnectTimeout. 443 у ноды работает надёжно (по нему идёт VPN). panel-over-443:
# nginx ноды на 443 проксирует секретный путь на локальную панель (127.0.0.1:server.port),
# мастер ходит к панели через `https://host:443/<panel_proxy_path>/<base_path>/...`.
# Гейт `PANEL_PROXY_ENABLED` (деф. False) + ПЕР-СЕРВЕР `servers.panel_proxy_path` (задаётся
# кнопкой в карточке ноды) — пока оба не выставлены, ходим прямо (прежнее поведение).
# SSH-туннель НЕ годится: ключ бэкенда на нодах с `no-port-forwarding` (харденинг).
PANEL_PROXY_ENABLED = _env_bool("PANEL_PROXY_ENABLED", False)
PANEL_PROXY_PORT = _env_int("PANEL_PROXY_PORT", 443)  # порт nginx-фронта ноды
# Опц. IP мастера для `allow <ip>; deny all;` на nginx-локации панели (пускаем к панели
# через 443 только мастер). Пусто → граница = длинный секретный путь + API-токен панели.
PANEL_PROXY_MASTER_IP = _env("PANEL_PROXY_MASTER_IP", "")

# Phase 3 (SWR): бэкофф пересборки несвежей (soft-флашнутой) записи кэша /sub. Несвежую
# запись /sub пробует пересобрать не чаще раза в это окно НА УСТРОЙСТВО (Redis-лок
# sub:rebuild:{id}), иначе упавшую ноду долбили бы на каждый рефреш; пока лок держится —
# отдаём last-good (serve-stale). НЕ hot (читается на /sub, дешёвый _env_int).
SUB_REBUILD_BACKOFF_SEC = _env_int("SUB_REBUILD_BACKOFF_SEC", 180)

# Фоновая пересборка кэша /sub (Phase 3e, ноя-2026): несвежую (stale) запись НЕ
# пересобираем синхронно (клиент ждал бы медленный веер к панелям — через CDN-фронт
# это рвалось «неизвестным типом контента»). Вместо этого ВСЕГДА отдаём last-good
# мгновенно, а пересборку запускаем В ФОНЕ. SUB_BG_REBUILD_ENABLED=false → старое
# поведение (синхронная пересборка на держателе лока) — мгновенный kill-switch.
SUB_BG_REBUILD_ENABLED = _env_bool("SUB_BG_REBUILD_ENABLED", True)
# ⚠️ ЖЁСТКИЙ потолок ОДНОВРЕМЕННЫХ фоновых пересборок НА ВОРКЕР (защита 100к: при
# массовом флаше кэша не плодим тысячи фоновых задач/коннектов к панелям — лишние
# СБРАСЫВАЮТСЯ, клиент уже получил last-good, обновится на следующем опросе). Пер-
# устройство и так троттлится локом SUB_REBUILD_BACKOFF_SEC (1 пересборка/180с/устр.).
SUB_BG_REBUILD_MAX_CONCURRENCY = _env_int("SUB_BG_REBUILD_MAX_CONCURRENCY", 12)

# ──────────── Партнёрка (промокоды блогеров + сейф + вывод USDT) ────────────
# Конвертация pending реф-заработка партнёра в USDT: cron раз/сутки берёт accrual'ы
# старше PARTNER_CONVERT_DELAY_DAYS (окно отката, hot-reload в business_settings) и по
# курсу Rapira переводит в converted (откату уже не подлежит). false = dry-run.
PARTNER_CONVERT_ENABLED = _env_bool("PARTNER_CONVERT_ENABLED", False)
# Курс RUB→USDT с биржи Rapira. URL/символ конфигурируемы (формат вне нашего контроля,
# парсер устойчив к shape); кэш в Redis на TTL. Прод должен иметь egress на api.rapira.net.
RAPIRA_RATE_URL = _env("RAPIRA_RATE_URL", "https://api.rapira.net/open/market/rates")
RAPIRA_RATE_SYMBOL = _env("RAPIRA_RATE_SYMBOL", "USDT/RUB")
RAPIRA_RATE_TTL_SEC = _env_int("RAPIRA_RATE_TTL_SEC", 60)
RAPIRA_RATE_TIMEOUT_SEC = _env_int("RAPIRA_RATE_TIMEOUT_SEC", 15)

# ──────────── Телеграм ────────────
BOT_TOKEN = _secret("BOT_TOKEN")
BOT_USERNAME = _env("BOT_USERNAME", "SihaVPN_bot")
CHANNEL_ID = _env_int("CHANNEL_ID", 0)
PROXY_URL = _env("PROXY_URL") or None
# api.telegram.org в РФ недоступен напрямую — бот (aiogram) ходит через
# PROXY_URL. Уведомления (notify_user → _send_telegram) шли через
# get_external_client() НАПРЯМУЮ → ConnectTimeout → всегда фолбэк на email
# (у promo при ENABLE_PROMO_EMAILS=false — молча в никуда). Флаг заворачивает
# TG API в тот же прокси, что и бот. True (дефолт) = как бот; False = напрямую
# (для хостов, где TG доступен без прокси). Работает только если PROXY_URL задан.
PROXY_TELEGRAM_API = _env_bool("PROXY_TELEGRAM_API", True)

# ПУЛ ПРОКСИ-НОД (`stores/proxy_pool.py`, ноя-2026). `PROXY_URL` задаёт ОДНУ ноду —
# она отвалилась (сняли/переустановили/ТСПУ) и у мастера молча умирают Telegram и
# платежи. При PROXY_POOL_ENABLED хост берётся из активных НЕ-origin нод (карточки в
# админке), креды/порт/схема — по-прежнему из PROXY_URL (у нод одни креды 3proxy, своих
# полей в карточке НЕ заводим). Нода проверяется живым запросом только при переключении.
# Деф. False: сперва убедись, что 3proxy поднят на нодах и креды совпадают с PROXY_URL.

# ──────────── Реле TG-уведомлений для нод (appaz-vpn bridge) ────────────
# Bridge-нода (CDN-origin в РФ) НЕ имеет прямого доступа к api.telegram.org.
# Чтобы она могла разово/многократно слать логин-пароль и статус установки в
# Telegram владельца, нода POST'ит на мастер (этот билинг-хост, он же раздаёт
# appaz-deploy), а мастер форвардит в Telegram через свой PROXY_URL
# (get_external_client уже проксирует api.telegram.org). Эндпоинт —
# POST /api/node-notify (api/web.py).
# Авторизация — DEPLOY-ТОКЕН ноды: пока на мастере жива директория раздачи
# <APPAZ_DEPLOY_DIR>/<token>, реле работает; удалил директорию (revoke:
# `rm -rf <APPAZ_DEPLOY_DIR>/<token>`) → и bootstrap (404), и реле (403) мертвы.
# APPAZ_DEPLOY_DIR — где publish.sh/node-cmd.sh держат per-token директории
# раздачи (PUBLISH_DIR без последнего сегмента-токена). Токен ограничен hex
# (анти-path-traversal в os.path.join), см. stores/node_notify.valid_relay_token.
APPAZ_DEPLOY_DIR = _env("APPAZ_DEPLOY_DIR", "/var/www/appaz-deploy")

# ──────────── Поддержка (sihasupport, эпик «Поддержка») ────────────
# Отдельный бот поддержки «клиент ↔ форум-топики» (замена LivegramBot). Токен — в
# credstore (как BOT_TOKEN), но НЕ в _REQUIRED: нужен только процессу sihasupport,
# иначе остальные сервисы падали бы без него. SUPPORT_TG_ENABLED=false (дефолт) —
# бот не запускается (гейт на выкат). SUPPORT_FORUM_CHAT_ID — id форум-супергруппы
# владельца (Topics ON, бот — админ с Manage Topics); 0 = не настроено.
# Бот ходит в Telegram через тот же PROXY_URL, что и основной (api.telegram.org в РФ).
SUPPORT_BOT_TOKEN = _secret("SUPPORT_BOT_TOKEN")
SUPPORT_BOT_USERNAME = _env("SUPPORT_BOT_USERNAME", "")
SUPPORT_FORUM_CHAT_ID = _env_int("SUPPORT_FORUM_CHAT_ID", 0)
SUPPORT_TG_ENABLED = _env_bool("SUPPORT_TG_ENABLED", False)
SUPPORT_MSG_MAX_LEN = _env_int("SUPPORT_MSG_MAX_LEN", 4000)

# Веб-livechat (Ф2): виджет поддержки на сайте + в ЛК. Клиент↔форум через Redis-реле
# бота (web→`support.to_forum`→бот постит в топик; ответ владельца в топике→бот
# →`support.web_reply:<thread>`→SSE в браузер). Мастер-гейт SUPPORT_WEB_ENABLED
# (деф. False): виджет не рендерится и /api/support/* отвечают 404-ом гейта.
# SSE-лимиты (анти-DoS): не больше N коннектов на IP, принудительный реконнект по
# idle (клиент сам переоткрывает EventSource), heartbeat чтобы прокси не рубил.
SUPPORT_WEB_ENABLED = _env_bool("SUPPORT_WEB_ENABLED", False)
SUPPORT_SSE_MAX_PER_IP = _env_int("SUPPORT_SSE_MAX_PER_IP", 3)
SUPPORT_SSE_IDLE_SEC = _env_int("SUPPORT_SSE_IDLE_SEC", 300)
SUPPORT_SSE_HEARTBEAT_SEC = _env_int("SUPPORT_SSE_HEARTBEAT_SEC", 20)
SUPPORT_WEB_HISTORY_LIMIT = _env_int("SUPPORT_WEB_HISTORY_LIMIT", 50)

# Операторы (Ф3): обращение = СЕССИЯ (эпизод), назначается оператору. ВСЕ флаги —
# НЕ секреты, живут в business_settings.json (Админка → Файлы), см. _HOT_KEYS ниже
# (мастер-гейт SUPPORT_OPERATORS_ENABLED, MAX_SLOTS, IDLE/GAP_HOURS, DISPATCH_*,
# SWEEP_INTERVAL_SEC, ARCHIVE_TTL_DAYS). Бот читает их при старте → менять +
# restart sihasupport.

# ──────────── База данных ────────────
DB_USER = _env("DB_USER", "siha_user")
DB_PASS = _secret("DB_PASS")
DB_NAME = _env("DB_NAME", "sihavpn")
DB_HOST = _env("DB_HOST", "127.0.0.1")
DB_PORT = _env_int("DB_PORT", 5432)
DB_POOL_MIN = _env_int("DB_POOL_MIN", 2)
DB_POOL_MAX = _env_int("DB_POOL_MAX", 10)

# ──────────── Redis ────────────
# Sprint 1.A.1+: используется arq worker'ом (Sprint 1.A.4), позднее —
# rate-limit (Sprint 2.A), sessions (Sprint 3.A), /sub cache (Sprint 3.C).
# Логические БД: 0 = arq job queue; 1 = rate-limit; 2 = sessions; 3 = /sub cache.
REDIS_HOST = _env("REDIS_HOST", "127.0.0.1")
REDIS_PORT = _env_int("REDIS_PORT", 6379)
REDIS_DB_ARQ = _env_int("REDIS_DB_ARQ", 0)
REDIS_DB_RATELIMIT = _env_int("REDIS_DB_RATELIMIT", 1)
REDIS_DB_SESSIONS = _env_int("REDIS_DB_SESSIONS", 2)
REDIS_DB_SUB_CACHE = _env_int("REDIS_DB_SUB_CACHE", 3)
# FSM-состояние бота (aiogram). Раньше было MemoryStorage (in-process defaultdict —
# запись на каждого юзера, который хоть раз тронул бота, НИКОГДА не удалялась → рост
# RAM с числом юзеров + стейт терялся на рестарте и не шарился между инстансами).
# Теперь RedisStorage c TTL: заброшенные flow-стейты сами протухают (bounded).
REDIS_DB_BOT_FSM = _env_int("REDIS_DB_BOT_FSM", 4)
# TTL FSM-ключей бота (сек). Flow'ы короткие (добавить устройство, пополнить, промокод);
# 6ч — щедрый запас на «юзер отвлёкся и вернулся». Активные шаги TTL обновляют.
BOT_FSM_TTL_SEC = _env_int("BOT_FSM_TTL_SEC", 21600)

# ──────────── Метрики (Sprint 1.D.1) ────────────
# Порты для /metrics endpoint'ов сервисов, которые не имеют свой HTTP-сервер.
# sihaweb/sihaadmin экспонируют через свой FastAPI на :8000/metrics, :8001/metrics.
# sihabot и sihaworker — отдельные prometheus_client.start_http_server.
METRICS_PORT_BOT = _env_int("METRICS_PORT_BOT", 9091)
# Worker: порт задаётся в systemd-юните через Environment=METRICS_PORT=910%i
# (sihaworker@1 → 9101, @2 → 9102, и т.д.) — этот дефолт используется только
# если запустить worker вручную без env-var (для отладки).
METRICS_PORT_WORKER_DEFAULT = _env_int("METRICS_PORT_WORKER_DEFAULT", 9100)
# Метрики слушают на 127.0.0.1 (внутри VDS, видит только VictoriaMetrics scrape).
METRICS_BIND = _env("METRICS_BIND", "127.0.0.1")

# ──────────── Веб-сервер ────────────
WEB_HOST = _env("WEB_HOST", "0.0.0.0")
WEB_PORT = _env_int("WEB_PORT", 8000)
# Все URL/бонусы/лимиты/комиссии живут в _HOT_KEYS (см. конец файла) и
# читаются через module-level __getattr__ (PEP 562). Это hot-reload:
# при сохранении business_settings.json через админку канал Redis
# «business_settings.invalidate» триггерит _bs._load() во всех процессах,
# и следующее чтение `config.BONUS_SUBSCRIBE` уже возвращает новое
# значение — без рестарта sihaweb/sihabot/sihaadmin.
#
# Ключи, доступные через config.X:
#   CABINET_BASE_URL, FALLBACK_CABINET_URL, CHANNEL_URL, SUPPORT_URL,
#   SUPPORT_EMAIL, BOT_URL, SUB_PROFILE_UPDATE_INTERVAL, SUB_WEB_PAGE_URL,
#   REFERRAL_URL_TEMPLATE, PLATEGA_RETURN_URL, PLATEGA_FAILED_URL,
#   PRICE_PER_DEVICE, DEFAULT_DEVICE_IP_LIMIT, BONUS_SUBSCRIBE,
#   BONUS_EMAIL_REGISTRATION, BONUS_SUBSCRIBE_PROMO, MIN_TOPUP_AMOUNT,
#   MIN_REFUND_AMOUNT, MAX_MAIN_BALANCE, REFUND_COMMISSION_PERCENT,
#   REFERRAL_DAILY_CAP, PROMO_MODE, CPA_FIRST_DEVICE_BONUS_RUB,
#   CPA_FIRST_TOPUP_BONUS_RUB, CPA_FIRST_TOPUP_THRESHOLD_RUB,
#   REFERRAL_REVSHARE_PERCENT, REFERRAL_PERCENT,
#   REFERRAL_FIRST_TOPUP_BONUS_RUB, REFERRAL_FIRST_TOPUP_THRESHOLD_RUB,
#   SESSION_TTL_DAYS, ENTRY_TOKEN_TTL_DAYS, EMAIL_CODE_RATE_LIMIT,
#   ENABLE_PROMO_EMAILS, SUB_MAX_UNIQUE_IPS, SUB_IP_WINDOW_DAYS,
#   SUB_IP_GROUP_PREFIX_V4, SUB_IP_GROUP_PREFIX_V6, SUB_EXEMPT_IPS,
#   APP_PICKER_ENABLED, APP_LINK_INCY_CRYPT1_ENABLED,
#   APP_LINK_HAPP_CRYPT5_ENABLED, APP_LINK_V2RAYTUN_CRYPT_ENABLED,
#   APP_LINK_PROVIDER_NAME.

# ──────────── Телеметрия клиентских устройств (этап исследования) ────────────
# Сбор сырых метаданных о каждом GET /sub/{id}: User-Agent (какое приложение —
# Hiddify/Karing/v2raytun/Shadowrocket и т.п.), IP, полный URL, все заголовки.
# Пишется fire-and-forget (нулевая задержка ответа), fail-soft (ошибка записи
# НЕ ломает выдачу подписки), в ответ клиенту ничего не попадает.
#
# SUB_TELEMETRY_ENABLED — kill-switch исследования. False = перехватчик
# полностью выключен (ни одной записи). Статический флаг (не hot-reload):
# смена требует рестарта sihaweb.
SUB_TELEMETRY_ENABLED = _env_bool("SUB_TELEMETRY_ENABLED", True)
# Опортунистический предел роста таблицы subscription_telemetry: при вставке
# изредка (см. telemetry_store) старые строки за пределами последних N по id
# удаляются. /sub — горячий эндпоинт, без ограничения таблица распухнет.
SUB_TELEMETRY_MAX_ROWS = _env_int("SUB_TELEMETRY_MAX_ROWS", 50_000)

# ──────────── Гео-файлы для клиентов (bootstrap geoip/geosite) ────────────
# Клиент на чистой ОС не может скачать geoip.dat/geosite.dat с github (блок в
# РФ) → routing внутри VPN-конфига ломается («узел github.com не найден»).
# Раздаём эти файлы со СВОЕГО домена подписки: GET /geo/geoip.dat,
# /geo/geosite.dat (клиент этот домен и так достаёт без VPN — за /sub).
#
# GEO_FILES_DIR — где sihaweb ищет .dat (обновляются scripts/update_geo_files.sh
# по systemd-timer). Если файла ещё нет — sihaweb сам подтянет его с
# GEO_MIRROR_BASE (fastly/jsdelivr — до него сервер достаёт) и закеширует.
GEO_FILES_DIR = _env("GEO_FILES_DIR") or str(BASE_DIR.parent / "geo")
GEO_MIRROR_BASE = _env(
    "GEO_MIRROR_BASE",
    "https://fastly.jsdelivr.net/gh/Loyalsoldier/v2ray-rules-dat@release",
)
# ВАЖНО: мастер-сервер в РФ может НЕ доставать github/зеркало напрямую. Тогда
# тянем гео через заграничный узел. ЕДИНЫЙ ИСТОЧНИК ИСТИНЫ — PROXY_URL (бот-прокси):
# по умолчанию GEO_FETCH_PROXY ПАДАЕТ на него, отдельно задавать НЕ нужно (меняешь
# прокси в одном месте — PROXY_URL). Задавай GEO_FETCH_PROXY ТОЛЬКО если для гео
# нужен ДРУГОЙ прокси, чем для бота. Оба пусты → качаем напрямую. (Тот же fallback
# на стороне скрипта — update_geo_files.sh читает .env.) Используется sihaweb
# (fetch-on-miss) и скриптом sihageo-update.
GEO_FETCH_PROXY = _env("GEO_FETCH_PROXY") or PROXY_URL

# ──────────── HWID-привязка подписки к устройству ────────────
# Клиенты (v2raytun и др.) шлют x-hwid — стабильный аппаратный ID. Замыкаем
# подписку на первое устройство (TOFU): дальше запрос с чужим hwid получает
# не ошибку, а stub-конфиг с «обновите ключ». Замок ТОЛЬКО по hwid (смена
# приложения на том же устройстве не блокирует); app/os/model лишь пишем.
#
# SUB_HWID_ENABLED — мастер-переключатель подсистемы (привязка+запись+проверка).
# False = как будто фичи нет.
SUB_HWID_ENABLED = _env_bool("SUB_HWID_ENABLED", True)
# SUB_HWID_ENFORCE — блокировать ли при несовпадении hwid.
#   True  (по умолчанию) — чужой hwid НЕ получает ссылку: отдаём stub «ключ
#         привязан к другому устройству». Привязанные подписки без IP-лимита.
#   False — только записываем привязку и считаем/логируем несовпадения, но
#         конфиг всё равно отдаём (режим наблюдения, если нужно обкатать).
# Несовпадения считаются и логируются в ОБОИХ режимах (для «Исследования логов»).
SUB_HWID_ENFORCE = _env_bool("SUB_HWID_ENFORCE", True)
# Кулдаун (часы) кнопки «Удалить» подключение в ЛК: удалённый HWID не сможет
# заново занять слот это время (даём привязать другое устройство). «Заблокировать»
# — permanent (без кулдауна). См. stores/hwid_connections.
SUB_HWID_DELETE_COOLDOWN_H = _env_int("SUB_HWID_DELETE_COOLDOWN_H", 1)
# Секрет-байпас No-HWID-блока (SUB_BLOCK_NO_HWID): /sub с заголовком
# `X-Sub-Debug: <этот секрет>` получит РЕАЛЬНЫЙ конфиг даже без x-hwid — чтобы
# владелец мог тестировать ключи (в т.ч. свои debug) через curl. Пусто (деф.) —
# секрет-байпас выключен (остаётся только авто-байпас debug-ключей). Держать в
# .env/credstore (это секрет), НЕ в business_settings. Сравнение — constant-time.
SUB_HWID_BYPASS_SECRET = _env("SUB_HWID_BYPASS_SECRET", "")

# ──────────── Phase 5: БС/обход через CDN (xHTTP + Yandex/Selectel/Timeweb) ────────────
# SUB_CDN_ENABLED — мастер-переключатель фичи обхода. Дефолт False → подписка и
# биллинг работают ровно как сейчас (flag-off parity — инвариант обратимости).
# Все CDN-ветки (АВТО-резерв, СВОБОДА, месячный БС-тариф) включаются только при
# True. Статический флаг (смена требует рестарта sihaweb).
SUB_CDN_ENABLED = _env_bool("SUB_CDN_ENABLED", False)
# Дефолты xHTTP packet-up для CDN-аутбаундов (эмитятся в JSON-подписку начиная с
# M2). scMinPostsIntervalMs поднят 30→100: меньше HTTP-запросов на ГБ (запросы —
# ≈половина счёта CDN), ценой чуть большей задержки (канал резервный, не для игр).
SUB_CDN_XHTTP_PATH = _env("SUB_CDN_XHTTP_PATH", "/api-test")
SUB_CDN_PADDING_KEY = _env("SUB_CDN_PADDING_KEY", "dc")
SUB_CDN_UPLINK_METHOD = _env("SUB_CDN_UPLINK_METHOD", "OPTIONS")
SUB_CDN_SC_MAX_EACH_POST_BYTES = _env_int("SUB_CDN_SC_MAX_EACH_POST_BYTES", 1000000)
SUB_CDN_SC_MIN_POSTS_INTERVAL_MS = _env_int("SUB_CDN_SC_MIN_POSTS_INTERVAL_MS", 100)
SUB_CDN_SC_MAX_BUFFERED_POSTS = _env_int("SUB_CDN_SC_MAX_BUFFERED_POSTS", 30)
# PLAIN-подписка обход-устройства: какие хосты эмитить для КАЖДОГО origin-входа
# (per-exit ссылки, xhttp+TLS). `own` — свой домен origin (прямой тест тоннеля
# origin→exit без CDN), `cdn` — CDN-фронт (боевой путь). Comma-sep, дефолт оба; позже
# можно сузить до `cdn` без правки кода. (JSON-подписку не трогает — там свой bypass_ctx.)
SUB_BYPASS_PLAIN_HOSTS = _env("SUB_BYPASS_PLAIN_HOSTS", "own,cdn")
# Интервал пинга observatory для АВТО-резерва (быстрее уводит на CDN при БС).
SUB_CDN_OBSERVATORY_INTERVAL = _env("SUB_CDN_OBSERVATORY_INTERVAL", "90s")
# Месячный воркер БС-тарифа (workers.bypass_billing, sihabypass.timer). Dry-run
# по умолчанию: считает решения (renew/expire/keep), но НЕ списывает и не
# отключает. Включить: BYPASS_BILLING_ENABLED=true (отдельно от SUB_CDN_ENABLED,
# чтобы можно было катать воркер в dry-run пока /sub-обход ещё выключен).
BYPASS_BILLING_ENABLED = _env_bool("BYPASS_BILLING_ENABLED", False)

# ──────────── Пулы v2: пул подключений + пер-пул overrides ────────────
# SUB_POOL_V2_ENABLED — мастер-флаг «пулов подключений» (pool_kind='connection':
# одно подключение наименее нагруженного сервера пула, JSON без observatory) и
# пер-пул переопределений (routing_ref / balancer_strategy / observatory_interval
# (+HAPP) / policy_uplink_only / policy_downlink_only; NULL-колонки → глобальный
# SUB_JSON_* конфиг). Дефолт False → /sub рендерит как раньше (flag-off parity).
SUB_POOL_V2_ENABLED = _env_bool("SUB_POOL_V2_ENABLED", False)
# SUB_LIFELINE_ENABLED / LIFELINE_UUID / LIFELINE_EMAIL — hot-reload через
# business_settings.json (Админка → Файлы), .env как фолбэк (значения — в _HOT_KEYS
# ниже). НЕ секреты уровня credstore: утечка бесполезна тому, у кого уже есть доступ
# к админке (lifeline-канал выпускает только Telegram+платёжки+сайт), поэтому держим
# их редактируемыми БЕЗ SSH. Смысл: lifeline-пул (pool_kind='lifeline') отдаёт
# paused/expired JSON-подпискам TG-only контейнер через ОБЩИЙ UUID (не глушится
# bulkDisable); реальная защита от абуза — серверный whitelist-routing на ноде
# (make_lifeline), клиентский TG-only routing — лишь UX.
# Параметры lifeline-инбаунда на ноде: VLESS+WS за nginx на :443 (TLS терминирует
# nginx, как обычные ws-каналы ноды) — БЕЗ отдельного порта наружу. listen — unix-
# сокет; nginx проксирует <path> → сокет. port номинальный (tag/БД панели).
NODE_LIFELINE_PORT = _env_int("NODE_LIFELINE_PORT", 10007)
NODE_LIFELINE_SOCKET = _env("NODE_LIFELINE_SOCKET", "/run/xray/lifeline.sock")
NODE_LIFELINE_PATH = _env("NODE_LIFELINE_PATH", "/api/lifeline")
# Маркер (подстрока в remark) выделенного lifeline-инбаунда — по нему бэкенд
# исключает его из ОБЫЧНЫХ device-подписок (panel.xray_api._is_lifeline_inbound):
# инбаунд несёт только общий LIFELINE_UUID + серверный whitelist/block-routing.
NODE_LIFELINE_INBOUND_MARKER = _env("NODE_LIFELINE_INBOUND_MARKER", "lifeline")
# Серверный whitelist lifeline: ВЫПУСКАЕМ наружу только эти домены/IP, ВСЁ
# остальное с lifeline-инбаунда → block (реальная защита от абуза). Пишется в
# routing ноды при make_lifeline (на ноде НЕ hot-reload — повторный прогон
# обновит). CSV xray domain/ip-выражений; правится в business_settings. Дефолт —
# Telegram + Platega + домен сайта; Lava и прочее добавляются в business_settings.
LIFELINE_ALLOW_DOMAINS_DEFAULT = "geosite:telegram,platega.io,lava.top,lava.ru,sihavpn.site"
LIFELINE_ALLOW_IPS_DEFAULT = "geoip:telegram"


def lifeline_allow_domains() -> list[str]:
    """Whitelist доменов lifeline (xray domain-выражения). hot-reload через
    business_settings; пусто → дефолт (Telegram+Platega+сайт)."""
    raw = (_bs.get_str("LIFELINE_ALLOW_DOMAINS")
           or _env("LIFELINE_ALLOW_DOMAINS", "") or LIFELINE_ALLOW_DOMAINS_DEFAULT)
    return [d.strip() for d in raw.split(",") if d.strip()]


def lifeline_allow_ips() -> list[str]:
    """Whitelist IP-выражений lifeline (geoip:telegram…). hot-reload через
    business_settings."""
    raw = (_bs.get_str("LIFELINE_ALLOW_IPS")
           or _env("LIFELINE_ALLOW_IPS", "") or LIFELINE_ALLOW_IPS_DEFAULT)
    return [p.strip() for p in raw.split(",") if p.strip()]

# ──────────── Автоочистка (устройства + soft-delete юзеров) ────────────
# Оба воркера — workers/auto_delete.py, запуск sihaautodelete.timer раз в
# сутки. Приоритет — best-effort: задержка допустима, атомарной точности не
# требуется (в отличие от sihabilling / /sub). Задача проходит всю базу
# запросами, не держит per-user счётчиков — держит нагрузку линейной от
# числа юзеров.
#
# AUTO_DELETE_DEVICES_ENABLED — kill-switch для авто-удаления устройств
# юзеров у которых ЛК остановлен ≥N дней. False = только dry-run логи
# «удалил бы X устройств», ничего не трогает.
AUTO_DELETE_DEVICES_ENABLED = _env_bool("AUTO_DELETE_DEVICES_ENABLED", False)

# Сколько дней ЛК должен быть в остановленном состоянии (subscription_stopped=TRUE),
# чтобы его устройства снялись с панелей и удалились из БД. Отсчёт — от
# текущего непрерывного stopped-состояния (subscription_stopped_at); если
# юзер пополнил и стопнулся снова — счётчик обнуляется естественно
# (subscription_stopped_at обновится). За 48ч и 24ч до deadline юзер
# получает предупреждение (TG best-effort + ЛК-inbox + email).
AUTO_DELETE_DEVICE_LK_STOPPED_DAYS = _env_int("AUTO_DELETE_DEVICE_LK_STOPPED_DAYS", 14)

# Сколько дней устройство не должно обращаться к /sub, чтобы юзеру ушло
# уведомление «удали устройство чтобы не платить зря». САМО УСТРОЙСТВО НЕ
# УДАЛЯЕТСЯ — только уведомление. Повторяется каждые N дней (тот же порог),
# пока юзер не удалит или не подключит устройство.
AUTO_DELETE_DEVICE_UNUSED_NOTIFY_DAYS = _env_int(
    "AUTO_DELETE_DEVICE_UNUSED_NOTIFY_DAYS", 7,
)

# AUTO_DELETE_USERS_ENABLED — kill-switch для soft-delete «мёртвых» аккаунтов.
# False = только dry-run.
AUTO_DELETE_USERS_ENABLED = _env_bool("AUTO_DELETE_USERS_ENABLED", False)

# Порог для soft-delete юзера. Все три условия ОДНОВРЕМЕННО:
#   • is_inactive=TRUE (бот в TG заблокирован — mark_inactive / bump_broadcast_failure)
#   • balance_main + balance_bonus = 0
#   • MIN(days_since_inactive_since, days_since_subscription_stopped_at) ≥ N
#     — оба срока должны выйти. Если бота заблокировали 40д назад, а ЛК
#     остановился только 5д назад — рано, ждём. Такой юзер удалится через
#     soft-delete (is_deleted=TRUE, tg_id сохранён, welcome-бонусы не выдадутся
#     повторно). Ровно режим 1 из админской модалки «удалить».
AUTO_DELETE_USER_INACTIVE_DAYS = _env_int("AUTO_DELETE_USER_INACTIVE_DAYS", 30)

# Concurrency воркера. TG API держит ~30 msg/sec суммарно; на 50k юзеров
# ежедневный полный проход укладывается в минуты даже при 10.
AUTO_DELETE_CONCURRENCY = _env_int("AUTO_DELETE_CONCURRENCY", 10)

# ──────────── Retention / cleanup (workers/cleanup.py) ────────────
# Воркер `sihacleanup.timer` в 04:00 МСК каждый день:
#   1. Агрегирует device_traffic_snapshots старше N дней в
#      devices.lifetime_traffic_up/down_bytes (не теряем сумму)
#   2. DELETE старых записей (батчами) из:
#      device_traffic_snapshots, notification_log, audit_log,
#      subscription_telemetry, device_ip_log
#   3. REFRESH MATERIALIZED VIEW user_traffic_total (раз в сутки)
#
# НЕ ТРОГАЕТ: transactions, payments, devices_history — юзер видит эту
# историю в ЛК/боте.
#
# CLEANUP_ENABLED=false → dry-run: воркер считает сколько бы удалил,
# в лог пишет «удалил бы X строк из tableY», ничего не трогает.
CLEANUP_ENABLED = _env_bool("CLEANUP_ENABLED", False)
CLEANUP_RETENTION_DAYS = _env_int("CLEANUP_RETENTION_DAYS", 60)
# Батчи DELETE — чтобы не блокировать таблицу на минуту при первом
# запуске (когда накопился хвост в миллионы строк). После первого прогона
# ежедневные приросты маленькие, батчи проходят мгновенно.
CLEANUP_BATCH_SIZE = _env_int("CLEANUP_BATCH_SIZE", 10000)

# ──────────── Bonus reminder (workers/notify_bonus_reminder.py) ────────
# 11:00 напоминание TG-юзерам, которые зарегистрировались, но не получили
# welcome-бонус (не подписались на канал). Три отправки за жизнь юзера:
# день 1, день 4, день 11 после регистрации.
# false → dry-run (только считает, не шлёт).
NOTIFY_BONUS_REMINDER_ENABLED = _env_bool("NOTIFY_BONUS_REMINDER_ENABLED", False)

# ──────────── Bonus lifecycle (workers/bonus_lifecycle.py, sihabonus, hourly) ──
# Почасовой воркер жизненного цикла бонус-устройства: в час истечения конвертит в
# тариф-приёмник + сразу списывает (месяц/день) или ставит паузу (нет денег / снят
# автопродление); за ~12/4/1ч до истечения шлёт напоминание, если баланса не хватает на
# списание. false → dry-run (считает решения, ничего не списывает/не шлёт).
BONUS_LIFECYCLE_ENABLED = _env_bool("BONUS_LIFECYCLE_ENABLED", False)
# Пороги напоминаний (часов до истечения), по убыванию. Дефолт 12/4/1.
BONUS_REMINDER_HOURS = _env("BONUS_REMINDER_HOURS", "12,4,1")

# «Пополнил, но устройство не подключается» — отдельное уведомление платящим
# (workers/notify_topup_idle.py, см. stores/topup_idle.py). Дефолт False =
# dry-run (воркер только логирует, кому БЫ ушло, но не шлёт) — как у остальных
# notify-воркеров. IDLE_HOURS: сколько устройство не в сети, чтобы считать
# «простаивает» (24). TOPUP окно [MIN, MAX) часов назад — «через сутки после
# пополнения» (24..48): при суточном запуске = одно уведомление на пополнение.
NOTIFY_TOPUP_IDLE_ENABLED = _env_bool("NOTIFY_TOPUP_IDLE_ENABLED", False)
NOTIFY_TOPUP_IDLE_IDLE_HOURS = _env_int("NOTIFY_TOPUP_IDLE_IDLE_HOURS", 24)
NOTIFY_TOPUP_IDLE_TOPUP_MIN_HOURS = _env_int("NOTIFY_TOPUP_IDLE_TOPUP_MIN_HOURS", 24)
NOTIFY_TOPUP_IDLE_TOPUP_MAX_HOURS = _env_int("NOTIFY_TOPUP_IDLE_TOPUP_MAX_HOURS", 48)

# Сумма для inline-кнопки «💳 Пополнить на N₽» в TG-уведомлениях о низком
# балансе (notify_balance_low). Кнопка дёргает тот же bot-callback, что и
# пресеты в меню баланса (bal:topupset:N), рядом — «✏️ Другая сумма».
# 100 входит в payments.TOPUP_PRESET_POOL. Если сумма < MIN_TOPUP_AMOUNT или
# выше лимита — bot-flow сам покажет ошибку валидации.
NOTIFY_QUICK_TOPUP_AMOUNT = _env_int("NOTIFY_QUICK_TOPUP_AMOUNT", 100)

# Ретрай отправки TG в notify_user на ТРАНЗИЕНТНЫХ (сетевых) ошибках.
# ConnectTimeout/ReadTimeout/... через флейковый egress-прокси роняли
# уведомление у TG-only юзеров (email-fallback пуст → «no available channel»):
# один POST моргнул — и всё. attempts — всего попыток (включая первую);
# backoff — базовая задержка (мс), растёт линейно (backoff·(i+1)). Фатальные
# ошибки (blocked/chat not found) и НЕ-сетевые НЕ ретраятся (нет смысла
# долбить). 3×800мс с запасом перекрывают секундный моргок прокси.
NOTIFY_TG_RETRY_ATTEMPTS = _env_int("NOTIFY_TG_RETRY_ATTEMPTS", 3)
NOTIFY_TG_RETRY_BACKOFF_MS = _env_int("NOTIFY_TG_RETRY_BACKOFF_MS", 800)

# TTL системных personal-уведомлений в ЛК (таблица notifications, колокольчик).
# Раньше balance/devices_paused создавались БЕЗ expires_at → висели у юзера
# вечно (в т.ч. «Подписка остановлена» после пополнения) и копились в БД (cleanup
# таблицу notifications не трогал). Теперь notify_personal ставит expires_at =
# now + TTL по умолчанию, а cleanup удаляет системные (created_by='system')
# строки старше TTL. Nudge/авто-удаление и так были на 14д. Admin-кампании
# (created_by='admin') под удаление НЕ попадают.
NOTIFY_INAPP_TTL_DAYS = _env_int("NOTIFY_INAPP_TTL_DAYS", 14)

# Кому разрешаем фреймить кабинет (CSP frame-ancestors) — чтобы меню-кнопка
# бота «🌐 Сайт» (Telegram Web App) открывала ЛК во встроенном webview
# Telegram Desktop. Без этого срабатывает анти-clickjacking (frame-ancestors
# 'none' + X-Frame-Options: DENY) → ERR_BLOCKED_BY_RESPONSE на ПК (на телефоне
# webview нативный, заголовок не бьёт). НЕ снимаем защиту: разрешаем только
# 'self' + перечисленные Telegram-origin. Список через пробел; если desktop-app
# представится другим origin — дописать сюда без правки кода.
TG_WEBAPP_FRAME_ANCESTORS = _env(
    "TG_WEBAPP_FRAME_ANCESTORS",
    "https://web.telegram.org https://telegram.org",
)

# Имперсонизация ЛК из админки: админ открывает ЛК юзера в iframe-модалке внутри
# админки (или в новой вкладке) — «смотреть глазами юзера» + полный доступ.
# ADMIN_IMPERSONATE_FRAME_ORIGIN — origin АДМИНКИ (напр. https://admin.siha.one),
# добавляется в CSP frame-ancestors ЛК, чтобы кросс-доменный iframe не блокировался
# (пусто → iframe в модалке не поднимется, работает только «в новой вкладке»).
# Инфра/bootstrap → в .env, НЕ в админку (меняет CSP, нужен рестарт sihaweb/sihaadmin).
ADMIN_IMPERSONATE_FRAME_ORIGIN = _env("ADMIN_IMPERSONATE_FRAME_ORIGIN", "")

# Main Mini App «Open» (снаружи — список чатов/профиль бота): initData от
# Telegram проверяем подписью бота (см. auth.validate_tg_webapp_init_data).
# Окно свежести auth_date — защита от воспроизведения старого initData
# (сутки по умолчанию; Telegram обновляет initData при каждом открытии).
TG_WEBAPP_INITDATA_TTL_SEC = _env_int("TG_WEBAPP_INITDATA_TTL_SEC", 86400)

# ──────────── Реконсайлер pending-платежей (event-triggered) ────────────
# Callback Platega — best-effort (60с + 3 ретрая × 5 мин, потом бросается),
# webhook может потеряться и оставить платёж «pending» навсегда. Джоба
# reconcile_pending_payments запускается ПО СОБЫТИЮ (при создании платежа
# в боте/вебе enqueue'им arq-задачу), опрашивает Platega по всем pending в
# окне и живёт пока не resolved / дедлайн — потом умирает (не cron).
# Singleton через Redis-лок: второй запуск сразу выходит, работающий цикл
# сам подхватит новый платёж. False = не запускать (fallback на webhook +
# ручной admin-sync).
PAYMENT_RECONCILE_ENABLED = _env_bool("PAYMENT_RECONCILE_ENABLED", True)
# Интервал опроса Platega внутри цикла (сек).
PAYMENT_RECONCILE_INTERVAL_SEC = _env_int("PAYMENT_RECONCILE_INTERVAL_SEC", 30)
# Окно «свежести» pending, который активно реконсайлим (мин). Старше —
# отдаём ручному admin-sync (Platega их уже точно закрыла/протухли).
PAYMENT_RECONCILE_WINDOW_MIN = _env_int("PAYMENT_RECONCILE_WINDOW_MIN", 40)
# Жёсткий потолок времени жизни одного цикла (мин) — страховка от вечного
# цикла (Platega экспайрит платёж ~15 мин → все pending resolve'ятся).
PAYMENT_RECONCILE_MAX_MINUTES = _env_int("PAYMENT_RECONCILE_MAX_MINUTES", 30)

# Админ-алерты (чарджбэк, антифрод hwid-hit) идут в ТОТ ЖЕ Telegram-форум,
# что и Grafana/Alertmanager (переиспользуем BOT_TOKEN + ALERTS_CHAT_ID из
# .env). message_thread_id направляет в конкретный топик форума. 0 = топик не
# задан (уйдёт в General); ALERTS_CHAT_ID=0 = алерты выключены.
# ALERTS_CHAT_ID / ALERTS_TOPIC_CRIT|WARN|INFO уже есть в .env (Alertmanager).
ALERTS_CHAT_ID = _env_int("ALERTS_CHAT_ID", 0)
# Новые топики под бизнес-алерты (создать в форуме, вписать thread_id). Если
# 0 — сообщение уйдёт в General того же форума. Можно указать один и тот же
# id для обоих (один топик на всё) или разные.
# ⚠️ ALERTS_TOPIC_{CHARGEBACK,ANTIFRAUD,PAYMENTS,NODES} — HOT-reload
# (business_settings, см. _HOT_KEYS): это НАШИ бизнес-топики, их не читает
# никто кроме нашего кода, поэтому правятся в Админка → Файлы без рестарта.
# Статиком `_env_int` тут объявлять НЕЛЬЗЯ — затенит PEP-562 __getattr__ и
# значение из JSON молча перестанет применяться (tests/test_business_settings
# это ловит). .env остаётся фолбэком.
# ALERTS_CHAT_ID и ALERTS_TOPIC_CRIT|WARN|INFO остаются в .env: их читает
# Alertmanager/Ansible напрямую (ansible/roles/common/tasks/read_env.yml).
ALERTS_TOPIC_CRIT = _env_int("ALERTS_TOPIC_CRIT", 0)

# ──────────── Чарджбэк-защита ────────────
# CHARGEBACKED webhook на уже confirmed платёж: списываем сумму с balance_main
# (уходит в минус) и шлём АДМИН-алерт. Бан НЕ автоматический — админ решает
# вручную в админке (кнопка «Забанить»). CHARGEBACK_FRAUD_THRESHOLD_RUB —
# только подсказка в алерте («похоже потрачено», если итог < -порога).
# False = чарджбэк не обрабатываем (старое поведение — noop).
CHARGEBACK_ENABLED = _env_bool("CHARGEBACK_ENABLED", True)
# Порог-подсказка «деньги потрачены» для алерта (₽). Действий не запускает.
CHARGEBACK_FRAUD_THRESHOLD_RUB = _env_int("CHARGEBACK_FRAUD_THRESHOLD_RUB", 20)
# Энфорс блокировки в /sub для ВРУЧНУЮ забаненных (hwid blacklist +
# is_chargeback_banned). False = бан проставлен, но /sub не блокирует.
CHARGEBACK_ENFORCE_ENABLED = _env_bool("CHARGEBACK_ENFORCE_ENABLED", True)

# ──────────── Pro-rata (посуточное списание за остаток дня) ────────────
# При активации устройства в середине дня (добавление / резюм после пополнения /
# включение автопродления / апгрейд тарифа) берём плату только за ОСТАТОК дня —
# по полным часам до полуночи, округляя вниз до PRORATE_ROUND_STEP. Полный день
# спишется как обычно в 00:00. False = старое поведение (без pro-rata, первый
# частичный день бесплатный до полуночи). См. stores/prorate.py.
PRORATE_ENABLED = _env_bool("PRORATE_ENABLED", True)
# Шаг округления pro-rata ВНИЗ (₽). 0.10 = округляем до 10 копеек в меньшую.
PRORATE_ROUND_STEP = _env_float("PRORATE_ROUND_STEP", 0.10)

# ──────────── JSON-подписка (Xray full-config) ────────────
# SUB_JSON_LOGLEVEL — уровень логирования в JSON-контейнере (поле xray `log`),
# применяется ко ВСЕМ клиентам (incy/happ/v2raytun). Раньше HAPP жёстко получал
# {"loglevel":"warning"}, а остальные — ничего (xray по умолчанию логирует как
# `warning`), из-за чего xray внутри клиента писал логи, они копились на
# устройстве (обычная «очистка кэша» их не удаляла — только «очистить все
# данные») и в какой-то момент роняли старт ядра: «пинг есть, интернета нет».
# Дефолт `none` — клиенту логи не нужны, ядро их не пишет. Валидные значения
# xray: none|error|warning|info|debug. Пустое значение → поле `log` не
# добавляется вовсе. HOT-reload (в _HOT_KEYS) — можно включить логи для короткого
# дебага из админки и вернуть none без рестарта; следующий /sub-рендер применит.

# SUB_JSON_BALANCER_STRATEGY — стратегия балансировщика JSON-контейнера
# (для ВСЕХ клиентов: INCY/HAPP/v2raytun). ВАЖНО: стратегия и тип observatory
# ходят ПАРОЙ (см. panel/xray_json._balancer_setup):
#   • `leastLoad` (дефолт) — `burstObservatory` + корзины RTT (500/1000/4000ms).
#   • `leastPing` — КЛАССИЧЕСКИЙ `observatory` (leastPing читает именно его; без
#     него конфиг не поднимается — был тайм-аут/«неизвестный тип контента» при
#     импорте). Полезен под ТСПУ: берёт самый отзывчивый outbound, не держит в
#     «быстрой» корзине ноду, теряющую пакеты.
# `random`/`roundRobin` — тоже валидны (observatory не нужен). Неизвестное →
# безопасный фолбэк на leastLoad. HOT-reload: переключается в админке без
# рестарта; следующий /sub-рендер применит (кэш 60с + refresh/авто-апдейт
# клиента). ⚠️ После переключения на leastPing проверить импорт на КАЖДОМ
# клиенте (INCY/HAPP/v2raytun) — ядро должно подняться и дать интернет.

# SUB_JSON_DECOY_REALITY — добавлять ли в JSON-контейнер фейковый
# VLESS-TCP-REALITY outbound ПЕРВЫМ (бейдж протокола «VLESS TCP REALITY» +
# имя контейнера). Добавляется ТОЛЬКО форк-клиентам (INCY/HAPP): они меряют
# пинг через burstObservatory, откуда decoy исключён. Vanilla xray
# (v2raytun) пингует каждый outbound и берёт пинг профиля с первого — decoy
# уронил бы контейнер в n/a, а бейджа (форк-фича) там всё равно нет, поэтому
# generic отдаётся без decoy. Decoy не входит в observatory/балансировщик и
# трафика не получает (tcp,udp → balancer из реальных тегов с fallbackTag).
# False = никакого decoy (имя/бейдж — из первого реального outbound'а).
# ДЕФОЛТ False — фейковое подключение убрано (лишний outbound в конфиге, только
# косметический бейдж). HOT-reload (в _HOT_KEYS ниже): включить обратно можно из
# админки без рестарта.

# SUB_JSON_DECOY_URI — decoy строится из этого реального подписочного URI
# (`vless://…security=reality…`), а не из синтетического 127.0.0.1. Реальный
# reality-endpoint не даёт «received real certificate» (нода узнаёт свой
# pbk/sid). С рабочим uid decoy пингуется (зелёный, без логов), с чужим — нода
# отклоняет на уровне VLESS, пинг n/a. Decoy всё равно вне
# observatory/балансировщика — трафик клиента через него не идёт.
#
# Значение — публичное (этот же URI уходит в каждую JSON-подписку клиентам),
# поэтому дефолт захардкожен здесь (специальный «бейдж»-endpoint). Переопределить
# без правки кода можно через .env (SUB_JSON_DECOY_URI=…); пустая строка в .env
# → синтетический decoy (reality на 127.0.0.1, показывается как нерабочий).
# Адрес = 193.164.155.58 (нода, сгенерировавшая ссылку): reality-ключи
# pbk/sid/sni привязаны к ней, на чужой ноде рукопожатие таймаутит.
_DECOY_URI_DEFAULT = (
    "vless://17f06500-f5e8-4143-8a70-2a4a62fc83e6@193.164.155.58:8443"
    "?encryption=none&fp=chrome&pbk=8cuRNQ-AkbBvOdbLnSes1ykQlugsnPH_QS9Y6r1m_gs"
    "&security=reality&sid=576f6c507e&sni=blog.api.www.cloudflare.com"
    "&spx=%2Fd68df571c4f3b3e&type=tcp#VLESS%20TCP%20REALITY"
)
# _env возвращает None если ключа нет в .env → берём дефолт; но если ключ ЗАДАН
# пустым ("") — уважаем это (синтетический decoy). Отличаем None от "".
_decoy_uri_env = _env("SUB_JSON_DECOY_URI")
SUB_JSON_DECOY_URI = _DECOY_URI_DEFAULT if _decoy_uri_env is None else _decoy_uri_env

# ──────────── Smart Routing (беклог 8.3 / 8.3.2) ────────────
# Гистерезис и защита от ping-pong при ночном rebalance. Применяются ТОЛЬКО
# в actor="nightly" пути (ручной admin-rebalance и manual override — идут
# без порогов, чтобы админ мог принудительно тестить и чинить состояние).
#
# SMART_ROUTING_HYSTERESIS_ENABLED — глобальный переключатель. False = ночной
# cron работает как в 8.3 (голый resolve_servers_for_plan без порогов).
SMART_ROUTING_HYSTERESIS_ENABLED = _env_bool(
    "SMART_ROUTING_HYSTERESIS_ENABLED", True,
)
# Минимальная разница нагрузки серверов, при которой rebalance инициируется.
# «Нагрузка» = SUM(delta_up_bytes + delta_down_bytes) за 24h на server_id
# (та же метрика что в resolve_servers_for_plan). Если ΔLoad < этого порога —
# оставляем на текущем сервере (нет смысла двигать за такую копейку).
# Default = 10 GB. Меньше — двигаем слишком часто, больше — теряем плюсы
# балансировки.
SMART_ROUTING_MIN_DIFF_BYTES = _env_int(
    "SMART_ROUTING_MIN_DIFF_BYTES", 10 * 1024 ** 3,
)
# Окно оценки трафика конкретного устройства — для защиты от ping-pong.
# Если юзер за этот период потребил > ΔLoad/2 байт, его перенос ПРИНОСИТ
# на новый сервер больше нагрузки чем разница между серверами — значит
# следующей ночью алгоритм захочет перенести его обратно. Оставляем на месте.
# Default = 7 дней (недельная агрегация сглаживает бытовые всплески).
SMART_ROUTING_DEVICE_TRAFFIC_WINDOW_DAYS = _env_int(
    "SMART_ROUTING_DEVICE_TRAFFIC_WINDOW_DAYS", 7,
)
# TRAFFIC_TRACK_ONLINE — часовой traffic_collector дополнительно дёргает
# POST /panel/api/clients/lastOnline и пишет devices.last_online_at (панельное
# «Был в сети»). Третий сигнал активности → убирает ложные «устройство давно
# не подключалось» у тех, кто коннектится, но почти не льёт трафик и не дёргает
# /sub. Дефолт True; False = не ходить за lastOnline (старые панели без
# эндпоинта и так fail-soft отдают пусто — флаг для явного отключения).
TRAFFIC_TRACK_ONLINE = _env_bool("TRAFFIC_TRACK_ONLINE", True)
# Окно оценки НАГРУЗКИ СЕРВЕРА (SUM(delta_up+delta_down) по server_id) —
# единая метрика для: выбора наименее загруженного сервера пула
# (resolve_servers_for_plan при add_device / ротации ключа), гистерезиса
# ночного ребаланса и сортировки серверов в /sub («самый свободный — первым»).
# Default = 24ч: новый сервер разгружается за сутки, а не «собирает всех» на
# месяц (раньше сортировка /sub считала за 30 дней — новый сервер месяц был
# «самым свободным» → на него лило всех).
SMART_ROUTING_LOAD_WINDOW_HOURS = _env_int(
    "SMART_ROUTING_LOAD_WINDOW_HOURS", 24,
)
# Ночной авто-ребаланс (cron 04:15). False = НЕ гонять по расписанию (устройства
# переезжают только on-demand: add_device / «обновить ключ» садятся на наименее
# загруженный сервер, + ручной прогон из админки «Ребаланс сейчас»). True =
# старое поведение (каждую ночь пере-резолвит и мягко перекидывает всю базу).
SMART_ROUTING_NIGHTLY_ENABLED = _env_bool(
    "SMART_ROUTING_NIGHTLY_ENABLED", False,
)
# Кэш карты нагрузки для СОРТИРОВКИ выдачи /sub («наименее загруженный из
# закреплённых серверов — первым»). Порядок пересчитывается раз в этот интервал
# (дефолт сутки), а не на каждый /sub-рефреш: (1) юзер просил «раз в сутки», (2)
# дешевле — один GROUP BY по device_traffic_snapshots в сутки глобально вместо
# одного на каждый cache-miss (на 100к юзерах это заметно). НЕ влияет на
# НАЗНАЧЕНИЕ серверов (add_device/ребаланс считают свежую нагрузку) — только на
# порядок отдачи уже закреплённых. Fail-soft: при ошибке Redis — прямой расчёт.
SUB_LOAD_ORDER_TTL_SEC = _env_int("SUB_LOAD_ORDER_TTL_SEC", 86400)


# ──────────── Экран выбора приложения + защита ссылки подписки ────────────
# При добавлении устройства (бот + кабинет) вместо мгновенного QR показываем
# выбор приложения (INCY/HAPP/v2RayTun; набор/бейджи/store-URL — пофайлово по
# ОС из core/apps.json → core/app_registry.py), затем per-app экран: QR +
# «зашифрованная под приложение» ссылка (core/app_links.build_app_link) +
# кнопки «Скачать»/«Добавить» (https-бридж GET /app/{app}/{device_id}).
#
# ГАРАНТИЯ «не падаем»: каждый энкодер обёрнут try/except → при недоступности
# (нет ключа / API лежит / неверный формат / битый apps.json) тихо откатывается
# на обычную import-ссылку. APP_PICKER_ENABLED (мастер-выключатель, при False —
# старый одиночный QR), APP_LINK_*_ENABLED и APP_LINK_PROVIDER_NAME — hot-reload
# (см. _HOT_KEYS в конце файла). Ключи/URL/pubkey ниже — статические (рестарт).

# INCY hide-url: заголовок `hide-url: 1` в /sub при UA=incy прячет URL подписки
# от Share/Copy/QR/backup внутри приложения (без ключа и без API). Дефолт — вкл.
SUB_INCY_HIDE_URL = _env_bool("SUB_INCY_HIDE_URL", True)

# INCY no-limit-enabled: заголовок `no-limit-enabled: 1` в /sub при UA=incy
# включает память-экономный режим Network Extension на iOS — держит фоновый
# процесс под лимитом 50 МБ, чтобы xhttp-транспорт (наш обход) не убивался
# системой и VPN не отваливался. Только ВКЛючает (ручной выбор юзера не трогает),
# на Android/Desktop игнорируется клиентом. Дефолт — вкл (разгрузка слабых iOS).
SUB_INCY_NO_LIMIT = _env_bool("SUB_INCY_NO_LIMIT", True)

# INCY crypt1 (локальный AES-256-GCM): ключ K1 публичный — зашит в клиенты INCY
# и опубликован в npm @incy/link-encoder. Здесь — уже выведенный 32-байтный K1
# в base64 (сверен с published fingerprint b6bf7084…; наш энкодер даёт байт-в-байт
# тот же wire `incy://crypt1/…`, что npm-пакет). Менять только если INCY введёт
# crypt2. Пусто → энкодер выключается, фолбэк на incy://import/.
INCY_CRYPT1_KEY_B64 = _env(
    "INCY_CRYPT1_KEY_B64", "9tQOoMioiZ18aC0Jug1BZd/is91F5rs+JcsjPPAMJGI=",
)

# HAPP crypt5 (внешний API): POST {"url":…} на этот эндпоинт → happ://crypt5/…
# Ответ кэшируется в Redis (ключ стабилен для устройства), TTL ниже. При
# недоступности API/таймауте и пустом кэше — фолбэк на сырой QR (у HAPP нет
# plain-import-deeplink'а).
HAPP_CRYPTO_API_URL = _env("HAPP_CRYPTO_API_URL", "https://crypto.happ.su/api-v2.php")
HAPP_CRYPTO_TIMEOUT_SEC = _env_int("HAPP_CRYPTO_TIMEOUT_SEC", 4)
HAPP_CRYPTO_CACHE_TTL_SEC = _env_int("HAPP_CRYPTO_CACHE_TTL_SEC", 86400)

# v2raytun crypt (локальный RSA-4096): публичный ключ опубликован в доке
# (docs/apps/v2raytun/deep-links.md). ФОРМАТ ОБЁРТКИ в доке НЕ описан
# («API появится позже», релиз с iOS 2.4.2), реализован наиболее вероятный
# вариант (PKCS1v15 + base64). APP_LINK_V2RAYTUN_CRYPT_ENABLED по умолчанию TRUE
# (отдаём v2raytun://crypt/). Если клиент не примет формат — ВЫКЛЮЧИТЬ флаг через
# business_settings, вернётся рабочий v2raytun://import/. Любая ошибка → фолбэк на import.
V2RAYTUN_CRYPT_PUBKEY = _env("V2RAYTUN_CRYPT_PUBKEY") or (
    "-----BEGIN PUBLIC KEY-----\n"
    "MIICIjANBgkqhkiG9w0BAQEFAAOCAg8AMIICCgKCAgEArK77160gyNm0olpdA+WO\n"
    "f1ClV4ndeRhBDYPQYs4hUq3YDwP1dQTdxaILcdnYJS2Wpfzqo8JiAvwhatBHJ2Kq\n"
    "p/KSll5JSoqYAKj+1GdSF+nOCXc3wBeGR8mD6KdSRnoAE+x6wZcydNggQluClcx3\n"
    "zTGjwWnBxUWfKlcQeHxHTtO+2i6Dga2o4it5J2uXOupEo9mrBZdc1BSKvrmoycMp\n"
    "iaRF4YKRhwY1jZnEjx2BKA/xFQIDiIFQIAIKKPNKoIWbnQ66lEJSOr1DuIVGYgdr\n"
    "xyupIQW3rvkGirybgx0+lIOn9J7c9doBDWHknOqGG0VeGKiVFMv5klG7KTsH89qe\n"
    "nXfgrGQVEknAeGOrMPgjF+Zs52eHLeaWXCr4sCRgvAoPeBfMTfavu/Y0mnufD8SN\n"
    "z8OdQSVT9jphXeM2YXtnwi971fsF97bykEK5ytco4zf9hgbEjioU7/cAvz20RyxY\n"
    "EFCouOZsGXkwlUq+xDEPRIyQj2OwGl5xpjDJ4uAq5Shi4EUk01wUfRzTVDQIWJXC\n"
    "O7Z9K4FcKRKY3m42fWr8fZl5rQbnmrLMLnD88n7VZBRkIhfnt7XHtTCVWBwCDqsG\n"
    "ceUX0Xf+ZwQ8tNYfE5ipy6RlkuZD8Ddlpk8qhstCBu82igNfRcSsJ5KT36aAhfZ+\n"
    "WYqjdHmjzdjEGJqpfg1K1JMCAwEAAQ==\n"
    "-----END PUBLIC KEY-----\n"
)

# ──────────── Тарифы и бонусы ────────────
# PRICE_PER_DEVICE, DEFAULT_DEVICE_IP_LIMIT, BONUS_*, PROMO_MODE — hot-reload
# (см. _HOT_KEYS в конце файла).

# П.12 anti-share grace period: сколько подряд-тиков крона (3 мин каждый)
# нарушение должно быть подтверждено чтобы дёрнуть kick. 2 = ~6 мин
# наблюдения — покрывает ghost-сессии при смене сети.
ANTI_SHARE_REQUIRED_CONFIRMATIONS = _env_int("ANTI_SHARE_REQUIRED_CONFIRMATIONS", 2)
# П.13: кулдаун между активациями промокодов у одного юзера. Anti-abuse:
# защита от «конвейерной» активации ферм после утечки списка кодов.
# Default = 6 часов. Значение в секундах. 0 = кулдаун отключён (dev).
PROMO_COOLDOWN_SECONDS = _env_int("PROMO_COOLDOWN_SECONDS", 6 * 3600)

# ──────────── Платежи (Platega) ────────────
# PLATEGA_BASE_URL — HOT (в _HOT_KEYS): их домены режет ТСПУ, резервный адрес меняем
# в Админка → Файлы без деплоя. Статической переменной тут быть НЕ ДОЛЖНО — она
# перекрыла бы __getattr__ (PEP 562 зовёт его, только если имени нет в модуле).
PLATEGA_MERCHANT_ID = _secret("PLATEGA_MERCHANT_ID")  # UUID магазина
PLATEGA_API_KEY = _secret("PLATEGA_API_KEY")          # X-Secret
# PLATEGA_RETURN_URL / PLATEGA_FAILED_URL — hot-reload (зависят от CABINET_BASE_URL).

# ──────────── Платежи (LAVA Business API) ────────────
# Второй провайдер приёма (см. docs/integrations/lava-api.md). Какие СПОСОБЫ он
# принимает — в реестре core/payment_methods.json (provider=lava), а не тут.
# LAVA_BASE_URL — HOT (в _HOT_KEYS), как у Platega: домен может смениться.
LAVA_SHOP_ID = _secret("LAVA_SHOP_ID")            # UUID проекта (ЛК → Проекты)
LAVA_SECRET_KEY = _secret("LAVA_SECRET_KEY")      # подпись НАШИХ запросов (Signature)
LAVA_WEBHOOK_SECRET = _secret("LAVA_WEBHOOK_SECRET")  # «дополнительный» ключ: проверка ВХОДЯЩИХ вебхуков

# ──────────── SMTP (для email-регистрации, эпик F) ────────────
SMTP_HOST = _env("SMTP_HOST")
SMTP_PORT = _env_int("SMTP_PORT", 465)
SMTP_USER = _env("SMTP_USER")
SMTP_PASS = _secret("SMTP_PASS")
SMTP_FROM = _env("SMTP_FROM") or SMTP_USER  # «От кого» — обычно совпадает с SMTP_USER
# Режим TLS:
#   SMTP_USE_TLS=true   — implicit SSL/TLS с первого байта (порт 465).
#   SMTP_USE_STARTTLS=true — plain подключение и потом STARTTLS-апгрейд (порт 587).
#   Оба false — plain без шифрования (НЕ используй для прода, только для теста).
SMTP_USE_TLS = (_env("SMTP_USE_TLS", "true") or "true").lower() not in ("0", "false", "no")
SMTP_USE_STARTTLS = (_env("SMTP_USE_STARTTLS", "false") or "false").lower() not in ("0", "false", "no")

# ──────────── HTTP-API почтовые сервисы (на порт 443) ────────────
# Альтернатива SMTP когда VDS-провайдер блокирует исходящие 25/465/587.
# Если задан RESEND_API_KEY — используется Resend (resend.com).
# Если RESEND нет, но задан UNISENDER_API_KEY — UniSender Go (российский).
# Если ничего из этого — обычный SMTP.
RESEND_API_KEY = _secret("RESEND_API_KEY")
UNISENDER_API_KEY = _secret("UNISENDER_API_KEY")
UNISENDER_FROM_NAME = _env("UNISENDER_FROM_NAME") or "SihaVPN"
# Имя в подписи писем («SihaVPN»)
SMTP_FROM_NAME = _env("SMTP_FROM_NAME", "SihaVPN")

# Секрет для подписи cookie-сессий (email-юзеры). itsdangerous.
# ОБЯЗАТЕЛЕН и должен быть отдельным от ADMIN_SECRET/BOT_TOKEN — иначе
# компрометация одного секрета валит и admin-cookie, и email-сессии.
# Сгенерируй: python -c "import secrets; print(secrets.token_urlsafe(48))"
# НЕ МЕНЯЙ после первого старта — иначе все email-сессии слетят.
#
# Читаем через _secret: сначала /run/credentials/<unit>/SESSION_SECRET
# (systemd-creds), потом env, потом .env. Инструкция по добавлению в
# credstore — CLAUDE.md → «Секреты и креды».
SESSION_SECRET = _secret("SESSION_SECRET")
SESSION_COOKIE_NAME = _env("SESSION_COOKIE_NAME", "siha_session")
# SESSION_TTL_DAYS, ENTRY_TOKEN_TTL_DAYS, EMAIL_CODE_RATE_LIMIT,
# ENABLE_PROMO_EMAILS — hot-reload (см. _HOT_KEYS).

# ──────────── Cloudflare Turnstile (защита от ботов, опционально) ────────────
# Если ключи заданы — Turnstile становится обязательным на формах входа
# и регистрации (вместо math-капчи). Получить ключи бесплатно:
# https://dash.cloudflare.com → Turnstile → Add site.
TURNSTILE_SITE_KEY = _env("TURNSTILE_SITE_KEY")
TURNSTILE_SECRET_KEY = _secret("TURNSTILE_SECRET_KEY")

# ──────────── Cloudflare DNS API (эпик доменов/IP, 2.4-CF) ────────────
# Токен для автопуша A-записей edge-доменов (dns_provider='cloudflare') через CF
# API: list/create/update/delete A по реестру целей. Скоуп МИНИМАЛЬНЫЙ — Zone.DNS
# Edit + Zone.Read на нужные зоны (dash.cloudflare.com → My Profile → API Tokens →
# Create Token → Edit zone DNS). Секрет → credstore (НЕ .env в проде, НЕ админка),
# нужен ТОЛЬКО юниту sihaadmin (пуш идёт из админ-эндпоинта). Пусто → кнопка
# «Пушнуть A-записи» отдаёт «CF_API_TOKEN не задан». Egress: api.cloudflare.com.
# У Selectel API НЕТ → там A-записи вбиваются вручную (админка лишь показывает).
CF_API_TOKEN = _secret("CF_API_TOKEN")

# Google Sign-In (публичный Client ID из Google Cloud Console, не секрет).
# Пусто → кнопка «Войти через Google» не показывается, эндпоинт отдаёт «не
# настроено». Проверка id_token — по публичным сертификатам Google (PyJWT+JWKS),
# секрет не нужен. Требует egress на www.googleapis.com (JWKS).
GOOGLE_CLIENT_ID = _env("GOOGLE_CLIENT_ID", "")

# ──────────── Безопасность подписки ────────────
# Сколько уникальных IP может ОДНОВРЕМЕННО (за SUB_IP_WINDOW_DAYS) использовать
# одно устройство. Когда лимит превышен, /sub возвращает 403 и юзеру надо
# обновить ключ через бот. IP сбрасываются на update_key. Адреса VPN-серверов
# (server.host) и IP из SUB_EXEMPT_IPS в счётчике не учитываются.
#
# Sprint 2.B hotfix: окно скользящее — IP старше SUB_IP_WINDOW_DAYS не считаются.
# Иначе через несколько месяцев мобильного использования (CGNAT, WiFi↔cell)
# счётчик растёт без bound'а и юзер ловит 403. Sprint 3.C переедет в Redis с
# sorted set и sliding-cleanup, пока — Postgres + time filter.
# SUB_MAX_UNIQUE_IPS, SUB_IP_WINDOW_DAYS, SUB_IP_GROUP_PREFIX_V4/V6,
# SUB_EXEMPT_IPS — hot-reload (см. _HOT_KEYS в конце файла).

# ──────────── VPN-серверы из .env (используются только при первой миграции) ────────────
SERVERS: list[dict] = []
_server_count = _env_int("SERVER_COUNT", 0)
for _i in range(1, _server_count + 1):
    _host = _env(f"SERVER{_i}_HOST")
    if _host:
        SERVERS.append({
            "name":      _env(f"SERVER{_i}_NAME", f"Server{_i}"),
            "scheme":    _env(f"SERVER{_i}_SCHEME", "https"),
            "host":      _host,
            "port":      _env_int(f"SERVER{_i}_PORT", 2053),
            "base_path": _env(f"SERVER{_i}_BASE_PATH", ""),
            "login":     _env(f"SERVER{_i}_LOGIN", "admin"),
            "password":  _env(f"SERVER{_i}_PASSWORD", "admin"),
        })

# ──────────── Bypass-адреса из .env (только для первой миграции) ────────────
_bypass_raw = _env("BYPASS_IPS", "") or ""
BYPASS_IPS = [ip.strip() for ip in _bypass_raw.split(",") if ip.strip()]


# ──────────── Устранение находок аудита (инфра-флаги, рестарт) ────────────
# Сколько ДОВЕРЕННЫХ reverse-proxy стоит перед приложением (наш nginx = 1).
# Определяет, какой hop в X-Forwarded-For считать реальным клиентом: XFF,
# пришедший от клиента, остаётся СЛЕВА, а nginx дописывает $remote_addr В КОНЕЦ
# ($proxy_add_x_forwarded_for) — значит доверять можно только правым hop'ам.
# Левый элемент подделывается клиентом (обход IP-rate-limit). Если перед nginx
# появится CDN — увеличить на число его хопов. См. core/utils.pick_real_ip.
REAL_IP_TRUSTED_HOPS = _env_int("REAL_IP_TRUSTED_HOPS", 1)

# Таймауты выделенного pub/sub-клиента Redis (core/redis_store.create_pubsub_client).
# Без socket_timeout зависшее recv() при молчаливом дропе соединения (NAT/LB, без
# RST) вешает подписчика НАВСЕГДА: исключения нет → реконнекта нет → процесс
# живёт со старым business_settings (расхождение настроек между сервисами).
PUBSUB_SOCKET_TIMEOUT_SEC = _env_int("PUBSUB_SOCKET_TIMEOUT_SEC", 15)
PUBSUB_CONNECT_TIMEOUT_SEC = _env_int("PUBSUB_CONNECT_TIMEOUT_SEC", 5)
# Интервал полинга сообщений (get_message(timeout=…)). Простой канала —
# норма, таймаут просто возвращает None.
PUBSUB_POLL_TIMEOUT_SEC = _env_int("PUBSUB_POLL_TIMEOUT_SEC", 1)
# Плановое пересоздание pub/sub-подписки. Детерминированная защита от
# «тихо мёртвого» соединения: даже если разрыв не диагностируется,
# подписка обновится не позже этого срока.
PUBSUB_MAX_CONN_AGE_SEC = _env_int("PUBSUB_MAX_CONN_AGE_SEC", 300)

# Потолок длины write-behind очереди IP-логов `sub:ipq` (stores/sub_cache).
# LPUSH+LTRIM: при деградации воркера очередь больше не растёт безгранично в
# памяти Redis (иначе OOM валит rate-limit + sub_cache + arq разом; а rate-limit
# на auth — fail-open, т.е. заодно открывается brute-force). Дропаем СТАРЕЙШИЕ:
# IP-лог вспомогательный, sliding-window счёт ведёт ZSET. 0 = без ограничения.
SUB_IPQ_MAX_LEN = _env_int("SUB_IPQ_MAX_LEN", 100_000)

# /metrics: TTL кэша ответа. Агрегация multiprocess-.db файлов — дорогая
# блокирующая операция (mmap ВСЕХ файлов каталога), а эндпоинт без auth =
# amplification-DoS. 0 = не кэшировать (прежнее поведение).
METRICS_CACHE_TTL_SEC = _env_int("METRICS_CACHE_TTL_SEC", 5)
# Allowlist источников /metrics (IP scraper'а, comma-sep). Пусто = проверка
# выключена (как раньше) — чтобы не отрезать существующий scrape при деплое.
METRICS_ALLOW_IPS = [
    ip.strip() for ip in (_env("METRICS_ALLOW_IPS", "") or "").split(",") if ip.strip()
]


# ──────────── Проверка обязательных переменных ────────────
# Список (имя, значение, min_len): min_len=0 → проверка только на пустоту.
# Секреты должны быть ≥ 32 символов случайной строки.
# ADMIN_PASSWORD/ADMIN_PASSWORD_HASH — проверяются отдельно ниже:
# нужно одно из двух.
_REQUIRED = [
    ("BOT_TOKEN",      BOT_TOKEN,       0),
    ("DB_PASS",        DB_PASS,         0),
    ("ADMIN_SECRET",   ADMIN_SECRET,   32),
    ("SESSION_SECRET", SESSION_SECRET, 32),
]

# Placeholder-маркеры из .env.example, которые точно НЕ должны попасть в прод.
_PLACEHOLDER_MARKERS = ("change_me", "your_secret_here", "siha-default")

_errors: list[str] = []
for _name, _val, _min_len in _REQUIRED:
    if not _val:
        _errors.append(f"  • {_name}: не задана")
        continue
    _val_lc = _val.lower()
    if any(m in _val_lc for m in _PLACEHOLDER_MARKERS):
        _errors.append(
            f"  • {_name}: содержит placeholder из .env.example "
            f"(найден один из {_PLACEHOLDER_MARKERS}) — задайте реальное значение"
        )
        continue
    if _min_len and len(_val) < _min_len:
        _errors.append(
            f"  • {_name}: слишком короткая ({len(_val)} символов, нужно ≥ {_min_len})"
        )

# Sprint 2.C.1: ADMIN_PASSWORD ИЛИ ADMIN_PASSWORD_HASH (одно обязательно).
_has_hash = bool(ADMIN_PASSWORD_HASH and (
    ADMIN_PASSWORD_HASH.startswith("$2a$")
    or ADMIN_PASSWORD_HASH.startswith("$2b$")
    or ADMIN_PASSWORD_HASH.startswith("$2y$")
))
_has_plain = bool(ADMIN_PASSWORD and len(ADMIN_PASSWORD) >= 12)
if not _has_hash and not _has_plain:
    if ADMIN_PASSWORD_HASH:
        _errors.append(
            "  • ADMIN_PASSWORD_HASH: не похоже на bcrypt-хеш "
            "(должен начинаться с $2a$/$2b$/$2y$)"
        )
    elif ADMIN_PASSWORD:
        _errors.append(
            f"  • ADMIN_PASSWORD: слишком короткая "
            f"({len(ADMIN_PASSWORD)} символов, нужно ≥ 12). "
            f"ИЛИ задайте ADMIN_PASSWORD_HASH (bcrypt)."
        )
    else:
        _errors.append(
            "  • ADMIN_PASSWORD или ADMIN_PASSWORD_HASH: ни один не задан. "
            "Один из двух обязателен — см. .env.example."
        )

if _errors:
    _cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    _cred_status = (
        f"да (юнит запущен через systemd, creds смонтированы в {_cred_dir})"
        if _cred_dir else
        "нет (dev-режим или юнит без LoadCredentialEncrypted=)"
    )
    sys.stderr.write(
        "\n❌ Ошибки конфигурации:\n"
        + "\n".join(_errors)
        + "\n\nОткуда config.py читает значения (в порядке приоритета):\n"
        f"  1) systemd-creds: {_cred_status}\n"
        f"  2) переменные окружения текущего процесса\n"
        f"  3) файл .env в корне репо ({REPO_ROOT / '.env'} — "
        f"{'существует' if (REPO_ROOT / '.env').is_file() else 'НЕ найден'})\n\n"
        "Как починить в проде (для каждого недостающего секрета):\n"
        "  1) Зашифровать значение в credstore (НЕ трогая остальные ключи):\n"
        "       echo -n 'ЗНАЧЕНИЕ' | sudo systemd-creds encrypt \\\n"
        "         --name=НАЗВАНИЕ - /etc/credstore.encrypted/НАЗВАНИЕ\n"
        "  2) Убедиться что все юниты, которые импортируют config, имеют\n"
        "     в drop-in (/etc/systemd/system/<unit>.service.d/credentials.conf)\n"
        "     строку LoadCredentialEncrypted=НАЗВАНИЕ:/etc/credstore.encrypted/НАЗВАНИЕ\n"
        "  3) sudo systemctl daemon-reload && sudo systemctl restart <unit>\n\n"
        "Для новой инсталляции секрет можно сгенерировать так:\n"
        "  python -c \"import secrets; print(secrets.token_urlsafe(48))\"\n\n"
    )
    raise OSError(
        f"Конфигурация не прошла валидацию: {len(_errors)} ошибка(ок). "
        f"См. вывод выше — там пошагово как добавить недостающий секрет в credstore."
    )


# ═════════════ Hot-reload через PEP 562 module __getattr__ ═════════════
#
# Бизнес-переменные (URL'ы, бонусы, лимиты, комиссии) читаются из
# business_settings.json через _HOT_KEYS. Каждое обращение
# `config.BONUS_SUBSCRIBE` из call-site'а вызывает соответствующий
# getter → тот читает _bs._settings, актуальный на момент запроса.
#
# Как долетают изменения после сохранения JSON:
#   1. Админ жмёт «Сохранить» в /admin → Файлы → business_settings.json.
#   2. stores/config_files.save_file пишет файл, вызывает
#      business_settings.invalidate_global() (async).
#   3. Тот делает _load() локально + Redis PUBLISH business_settings.invalidate.
#   4. Все процессы (sihaweb, sihabot, sihaadmin, sihaworker@) подписаны
#      через business_settings.subscribe_invalidations (запуск из lifespan);
#      получив событие, каждый вызывает _load().
#   5. Следующее обращение config.X в любом процессе возвращает новое
#      значение. Никакого рестарта.
#
# Ограничение hot-reload: значения, использованные однократно на этапе
# инициализации модулей (например, TimedSerializer в core/auth.py читает
# SESSION_TTL_DAYS один раз при импорте), обновятся только после
# рестарта. Для тех, что читаются per-request (config.MIN_TOPUP_AMOUNT в
# валидации сумм, config.BONUS_SUBSCRIBE при выдаче бонуса) — hot-reload
# работает мгновенно.


def _hot_cabinet_base_url() -> str:
    return (
        _bs.get_str("CABINET_BASE_URL")
        or _env("CABINET_BASE_URL")
        or f"http://127.0.0.1:{WEB_PORT}"
    ).rstrip("/")


def _hot_sub_exempt_ips() -> set[str]:
    raw = _bs.get_str("SUB_EXEMPT_IPS") or _env("SUB_EXEMPT_IPS", "") or ""
    return set(ip.strip() for ip in raw.split(",") if ip.strip())


def _valid_sub_path(s: str) -> str:
    """Путь подписки (Часть 2): РОВНО 8 букв/цифр. Иначе '' (→ легаси /sub).
    Дублирует stores.bypass.valid_sub_path, чтобы config не тянул stores."""
    s = (s or "").strip()
    return s if (len(s) == 8 and s.isalnum() and s.isascii()) else ""


_HOT_KEYS = {
    # Lifeline (business_settings.json — Админка → Файлы, без SSH; НЕ секреты уровня
    # credstore — утечка бесполезна при уже полученном доступе к админке):
    "SUB_LIFELINE_ENABLED":   lambda: _bs.get_bool("SUB_LIFELINE_ENABLED", _env_bool("SUB_LIFELINE_ENABLED", False)),
    "LIFELINE_UUID":          lambda: _bs.get_str("LIFELINE_UUID", _env("LIFELINE_UUID", "")),
    "LIFELINE_EMAIL":         lambda: _bs.get_str("LIFELINE_EMAIL", _env("LIFELINE_EMAIL", "lifeline")),
    # Имя lifeline-контейнера в клиенте (не имя ноды) — чтобы юзер видел «Телеграм»,
    # а не «NL Нидерланды». Значок ✈️ ≈ Telegram; правится в business_settings.
    "LIFELINE_CONTAINER_NAME": lambda: _bs.get_str("LIFELINE_CONTAINER_NAME", _env("LIFELINE_CONTAINER_NAME", "✈️ Телеграм")),
    # URL раздачи мастера (appaz-vpn тарбол) для кнопки «Обновить агент на нодах» —
    # бэкенд шлёт его нодам глаголом update-agent. Гейтит только appaz-vpn/ тарбол
    # (утечка безвредна, см. appaz-vpn/CLAUDE.md), поэтому тоже в business_settings.
    "NODE_DEPLOY_BASE_URL":   lambda: _bs.get_str("NODE_DEPLOY_BASE_URL", _env("NODE_DEPLOY_BASE_URL", "")),
    # Deploy-URL для беков — теперь ТОЛЬКО разовый HTTP-ФОЛБЭК перехода (ноя-2026): агент бека
    # обновляется РЕЛЕЕМ БАЙТОВ (exit отдаёт беку свой deploy/ по egress-ключу, бек НЕ ходит в
    # HTTP). Но у уже поднятого бека СТАРЫЙ агент без глагола recv-agent → exit один раз подтянет
    # его через HTTP update-agent <этот URL>, чтобы завести recv-agent; дальше — только релей.
    # Пусто → фолбэк на NODE_DEPLOY_BASE_URL; оба пусты → старого бека переподнять (bootstrap).
    "NODE_BEK_DEPLOY_BASE_URL": lambda: _bs.get_str("NODE_BEK_DEPLOY_BASE_URL", _env("NODE_BEK_DEPLOY_BASE_URL", "")),
    # Реле TG-уведомлений для нод appaz-vpn (bridge в РФ без доступа к api.telegram.org):
    # мастер форвардит TG ноды через свой PROXY_URL. Мастер-гейт — деф. OFF (эндпоинт
    # POST /api/node-notify отдаёт 404, пока не включишь). Рейт-лимит на deploy-токен
    # в час (анти-абуз, если токен утёк до revoke). См. core/config APPAZ_DEPLOY_DIR.
    "APPAZ_NOTIFY_RELAY_ENABLED": lambda: _bs.get_bool("APPAZ_NOTIFY_RELAY_ENABLED", _env_bool("APPAZ_NOTIFY_RELAY_ENABLED", False)),
    "APPAZ_NOTIFY_RATE_PER_HOUR": lambda: _bs.get_int("APPAZ_NOTIFY_RATE_PER_HOUR", _env_int("APPAZ_NOTIFY_RATE_PER_HOUR", 30)),
    # Мастер→нода SSH-оркестрация (node_ssh). Feature-гейт → business_settings (не секрет,
    # правится из админки без деплоя). .env — фолбэк. Без него egress/clean-exits/provision
    # не идут живьём (node_ssh.run вернёт NODE_SSH_ENABLED=false).
    "NODE_SSH_ENABLED": lambda: _bs.get_bool("NODE_SSH_ENABLED", _env_bool("NODE_SSH_ENABLED", False)),
    "EGRESS_BACK_ENABLED": lambda: _bs.get_bool("EGRESS_BACK_ENABLED", _env_bool("EGRESS_BACK_ENABLED", False)),
    "EGRESS_VIA_EXIT_ENABLED": lambda: _bs.get_bool("EGRESS_VIA_EXIT_ENABLED", _env_bool("EGRESS_VIA_EXIT_ENABLED", False)),
    # fp ПО УСТРОЙСТВУ (эпик шаблонов, ноя-2026): на КАЖДОМ /sub uTLS-fp в теле подменяется
    # под UA устройства-запроса взвешенным round-robin (перевыбор per-request ПОВЕРХ кэша —
    # тело не пересобирается, на ноды не ходим). Правила — пер-шаблон (маркер @tpl в remark)
    # + ГЛОБАЛЬНЫЙ fallback для инбаундов без маркера (уже выданные подписки). Деф. False →
    # прод не трогаем (fp = как в конфиге ноды). Чистая логика — stores/conn_templates.
    "SUB_FP_PER_DEVICE_ENABLED": lambda: _bs.get_bool("SUB_FP_PER_DEVICE_ENABLED", _env_bool("SUB_FP_PER_DEVICE_ENABLED", False)),
    # Мастер отдаёт ноде ВКЛючённые шаблоны подключений (GET /api/node/conn-templates?token=),
    # гейт как у node-notify: токен-директория раздачи + этот флаг. apply-templates.sh на ноде
    # тянет их и создаёт инбаундами через 3x-ui API. Деф. False (эндпоинт → 404 пока не включат).
    "NODE_TEMPLATES_SERVE_ENABLED": lambda: _bs.get_bool("NODE_TEMPLATES_SERVE_ENABLED", _env_bool("NODE_TEMPLATES_SERVE_ENABLED", False)),
    # Саморегистрация ноды на мастере (эпик бек/exit, ноя-2026): нода скриптом поднятия
    # POST'ит на мастер /api/node/enroll-exit (создать/изменить карточку) или /enroll-bek
    # (прикрепить бек к карточке по id). Авторизация — деплой-токен ноды (dir-gated, как
    # conn-templates/node-notify). Пишет панель-креды в биллинг → деф. False (эндпоинты 404).
    "NODE_ENROLL_ENABLED": lambda: _bs.get_bool("NODE_ENROLL_ENABLED", _env_bool("NODE_ENROLL_ENABLED", False)),
    # Пароль на токен заведения ноды (ноя-2026). Когда у токена задан пароль, поднятие ноды
    # требует его: bootstrap спрашивает пароль → мастер верифицирует (POST /api/node/token-auth)
    # → выдаёт HMAC-тикет → enroll-эндпоинты требуют тикет. Это KILL-SWITCH: False → гейт
    # отключён (token-auth всегда ok без тикета, enroll тикет не проверяет = прежнее поведение).
    # Деф. True — пароль применяется ПЕР-ТОКЕН (только если задан), безопасно для токенов без него.
    "NODE_TOKEN_PASSWORD_ENABLED": lambda: _bs.get_bool("NODE_TOKEN_PASSWORD_ENABLED", _env_bool("NODE_TOKEN_PASSWORD_ENABLED", True)),
    # Запрашивать ли выбор ОС при добавлении НОВОГО устройства (бот + ЛК). fp теперь по UA
    # запроса → ОС на подписке стала рудиментом. False → пропускаем шаг выбора ОС (os='any',
    # пикер приложений показывает ВСЕ приложения). Уже выданные подписки с сохранённой ОС —
    # как есть. Деф. True = прежнее поведение (прод не трогаем, владелец выключит по готовности).
    "DEVICE_OS_PICKER_ENABLED": lambda: _bs.get_bool("DEVICE_OS_PICKER_ENABLED", _env_bool("DEVICE_OS_PICKER_ENABLED", True)),
    # Оплата ТОЛЬКО на сайте (вынос продажи из Telegram). True → в БОТЕ и в MINI APP
    # кнопки/флоу пополнения заменяются ссылкой на ЛК В БРАУЗЕРЕ, а /api/payment/create
    # (внешний Platega) остаётся для САЙТА. False → оплата доступна везде (как раньше).
    # ⚠️ ДЕФ. FALSE (ноя-2026): Павел Дуров официально заявил, что правило Stars-only НЕ
    # касается VPN-ботов в авторитарных странах («VPN bots in authoritarian countries
    # are exempt… can take any payment»). Для sihavpn (РФ) комплаенс-давления НЕТ →
    # биллинг оставляем как раньше. Весь механизм (бот/Mini App/сайт + гейт has_paid)
    # ОСТАВЛЕН под флагом на будущее (если освобождение изменят / для др. рынков) —
    # включить = True в business_settings, мгновенно, без деплоя. Детект Mini App —
    # клиентский (sessionStorage siha_ctx_tg). Гейт пер-юзер — site_only_for_user(flag,
    # has_paid). См. HANDOFF → «Оплата только на сайте».
    "PAY_SITE_ONLY_ENABLED": lambda: _bs.get_bool("PAY_SITE_ONLY_ENABLED", _env_bool("PAY_SITE_ONLY_ENABLED", False)),
    # Имперсонизация ЛК из админки (вход в ЛК юзера «глазами юзера»). Мощная
    # возможность → деф. False, включать осознанно; защищена паролем админа +
    # одноразовым токеном + аудитом. Гейтит и admin-эндпоинт, и cabinet-роут.
    "ADMIN_IMPERSONATE_ENABLED": lambda: _bs.get_bool("ADMIN_IMPERSONATE_ENABLED", _env_bool("ADMIN_IMPERSONATE_ENABLED", False)),
    # Кнопки карточки подписки (Сайт/Поддержка/Бот у INCY/HAPP/v2raytun) ведут на
    # САЙТ — лендинг `/` (cookie→ЛК, иначе форма входа: Telegram-через-бота / Google
    # / email). Юзер попадает в СВОЙ ЛК ПО ВХОДУ (ссылка НЕ авторизует — безопасно
    # при утечке конфига), оплата — на сайте. Деф. False (раскатка под флагом; OFF —
    # прежние кнопки на боты). Новые ссылки подхватываются на следующем /sub-рефреше.
    "SUB_LOGIN_LINK_ENABLED": lambda: _bs.get_bool("SUB_LOGIN_LINK_ENABLED", _env_bool("SUB_LOGIN_LINK_ENABLED", False)),
    # Ротация ключа («обновить ключ»): in-place update кред через clients/update вместо
    # delete+recreate. Меняет UUID/password/auth (отзыв старого доступа по всем протоколам),
    # но СОХРАНЯЕТ email-keyed счётчик трафика и totalGB (квота не сбрасывается — сброс только
    # месячным bypass_billing). Дефолт False (rollout под флагом; при провале update или если
    # новый UUID не пропагировался в settings.clients инбаундов — авто-фолбэк на delete+recreate).
    "SUB_ROTATE_INPLACE":     lambda: _bs.get_bool("SUB_ROTATE_INPLACE", _env_bool("SUB_ROTATE_INPLACE", False)),
    # Ленивая активация подписки (эпик окт-2026): списывать НЕ при создании, а при
    # ПЕРВОМ /sub (приложение тянет конфиг). Создание — без проверки баланса и без
    # списания; при первом /sub считаем pro-rata остатка суток НА ТОТ момент и
    # списываем (не хватает → пауза с lifeline, активируем при следующем /sub с
    # деньгами). В истории 2 записи: «Добавлена» и «Активирована» подписка. Дефолт
    # False — выкат под флагом, прод не меняется; включить в админке после проверки
    # на debug-подписке. См. stores/activation.py, device_service.activate_device,
    # web._get_subscription_impl, billing (pending не биллится).
    "DEFERRED_ACTIVATION_ENABLED": lambda: _bs.get_bool("DEFERRED_ACTIVATION_ENABLED", _env_bool("DEFERRED_ACTIVATION_ENABLED", False)),
    # Уведомления о подключении устройства к подписке (fire-and-forget на /sub,
    # дедуп через notification_log): «Подписка активирована» при первом /sub +
    # «В подписку добавлено новое устройство» при новом HWID-слоте (месячные N-HWID),
    # с моделью/приложением/ОС из HWID-заголовков. Требует SUB_HWID_ENABLED (инфа из
    # тех же заголовков). Дефолт True; выключить — флаг в админке. См.
    # web._get_subscription_impl, notifications.notify_subscription_activated/_device_added.
    "SUB_CONNECT_NOTIFY_ENABLED": lambda: _bs.get_bool("SUB_CONNECT_NOTIFY_ENABLED", _env_bool("SUB_CONNECT_NOTIFY_ENABLED", True)),
    # No-HWID блок: /sub без x-hwid (взломанный клиент / curl) → фейковый конфиг +
    # announce «приложение не поддерживается», БЕЗ lifeline и БЕЗ упоминания hwid
    # (иначе подделают в curl). Байпас: debug-ключи (sub_is_debug) + секрет-заголовок
    # `X-Sub-Debug: SUB_HWID_BYPASS_SECRET`. Дефолт False — выкат под флагом (включить
    # в админке, когда клиенты заведомо шлют hwid). Текст — bot_messages
    # `sub_unsupported_announce`. См. web._get_subscription_impl, hwid_connections.no_hwid_block.
    "SUB_BLOCK_NO_HWID": lambda: _bs.get_bool("SUB_BLOCK_NO_HWID", _env_bool("SUB_BLOCK_NO_HWID", False)),
    # Кнопки карточки подписки по типу клиента: «Поддержка» (support-url) → бот
    # поддержки (SUPPORT_URL); «Канал/Бот» форков INCY/HAPP (announce-url) → ВПН-бот
    # (BOT_URL); v2raytun (generic, читает только announce-url) → бот поддержки.
    # Деф. True. OFF → всё = sub_settings.support_url (прежнее поведение, откат).
    # См. xray_json.subscription_button_urls, web._build_sub_response.
    "SUB_SUPPORT_BUTTONS_V2": lambda: _bs.get_bool("SUB_SUPPORT_BUTTONS_V2", _env_bool("SUB_SUPPORT_BUTTONS_V2", True)),
    # «Умные» ссылки карточки подписки: НАБОР кнопок (сайт/бот/бот-поддержки)
    # выбирается по способам входа юзера (есть TG / есть почта) × числу слотов
    # ссылок приложения (apps.json link_slots): только TG→бот; только почта→сайт;
    # оба → 1 слот=сайт, 2=бот+сайт, 3=сайт+бот+бот поддержки. Сайт = CABINET_BASE_URL
    # (лендинг сразу открывает вход, БЕЗ токенов). Деф. False → прежнее поведение
    # (SUB_SUPPORT_BUTTONS_V2 / SUB_LOGIN_LINK_ENABLED). Пер-юзер гейт в
    # web._build_sub_response; чистая логика — stores.sub_buttons (тест=бой).
    "SUB_LINK_SMART_ENABLED": lambda: _bs.get_bool("SUB_LINK_SMART_ENABLED", _env_bool("SUB_LINK_SMART_ENABLED", False)),
    # Роли CDN-фронтов (cdn_fronts.role_bypass/role_sub) + раздача РАЗНЫХ CDN по
    # авто-дублям обхода одному клиенту (round-robin по дублям). Деф. True:
    # role_bypass деф. TRUE у всех фронтов → обход как раньше, но у origin с ≥2
    # фронтами авто-дубли получают разные CDN; одиночный фронт → байт-в-байт как
    # было. role_sub — хост URL подписки (Часть 2). OFF → легаси (один фронт обхода
    # на устройство, без фильтра ролей). См. stores/bypass.distribute_exit_fronts/
    # bypass_role_fronts/sub_role_fronts/pick_sub_front, web.get_subscription.
    "SUB_CDN_ROLES_ENABLED": lambda: _bs.get_bool("SUB_CDN_ROLES_ENABLED", _env_bool("SUB_CDN_ROLES_ENABLED", True)),
    # Часть 2 — новый путь подписки + хост CDN-подписки. SUB_PATH: РОВНО 8 букв/цифр
    # (владелец задаёт в business_settings; оркестратор назначает origin nginx location
    # на этот путь). Невалидно/пусто → легаси /sub. ⚠️ смена SUB_PATH требует рестарта
    # sihaweb (маршрут регистрируется при старте). SUB_HOST_CDN_ENABLED (деф. False):
    # «готово на 100%» — пока OFF новые ссылки строятся как раньше (/sub на мастере);
    # ON → новые ссылки используют SUB_PATH, хост = домен role_sub-фронта устройства
    # (sticky devices.sub_front_id) либо мастер. Старые /sub-ссылки живут всегда.
    "SUB_PATH":               lambda: _valid_sub_path(_bs.get_str("SUB_PATH", _env("SUB_PATH", ""))),
    "SUB_HOST_CDN_ENABLED":   lambda: _bs.get_bool("SUB_HOST_CDN_ENABLED", _env_bool("SUB_HOST_CDN_ENABLED", False)),
    # SUB_EDGE_DOMAINS_ENABLED (hot, деф. True): реестр edge-доменов (purpose=sub,
    # пер-тариф) имеет приоритет над cdn_fronts.role_sub при выборе хоста /sub —
    # тариф с ≥2 sub-доменами раздаёт ссылку round-robin по ним (sticky по клиенту,
    # devices.sub_edge_domain_id). Нет sub-доменов тарифа → легаси cdn_fronts/мастер.
    # Действует только при SUB_HOST_CDN_ENABLED. False = kill-switch (всегда легаси).
    "SUB_EDGE_DOMAINS_ENABLED": lambda: _bs.get_bool("SUB_EDGE_DOMAINS_ENABLED", _env_bool("SUB_EDGE_DOMAINS_ENABLED", True)),
    # LK_EDGE_DOMAINS_ENABLED (hot, деф. False): ссылка ЛК в боте («Личный кабинет»)
    # отдаётся через edge-домен с галкой serve_lk (round-robin по таким доменам), а не
    # через CABINET_BASE_URL. Домен с serve_lk ДОЛЖЕН проксировать маршруты ЛК
    # (/cabinet,/auth/,/api/) — у sub-домена это добавляется к пути подписки при
    # «Раскатать живьём». OFF = kill-switch (ссылка всегда на CABINET_BASE_URL).
    "LK_EDGE_DOMAINS_ENABLED": lambda: _bs.get_bool("LK_EDGE_DOMAINS_ENABLED", _env_bool("LK_EDGE_DOMAINS_ENABLED", False)),
    # SHORT_UUID_ENABLED (hot, деф. False): НОВЫЕ device_id (= vless-id на нодах = компонент
    # URL подписки) генерятся как HEX12 (12 hex) вместо uuid4 — короткий id в пути против
    # блокировки ТСПУ по длинным UUID. xray принимает строку <30 байт как vless id (маппит в
    # UUIDv5). Касается ТОЛЬКО новых/ротируемых устройств; существующие длинные — миграцией
    # (ротация ключа). OFF → uuid4 как раньше. Бэкенд уже сам генерит id и шлёт на панели.
    "SHORT_UUID_ENABLED":     lambda: _bs.get_bool("SHORT_UUID_ENABLED", _env_bool("SHORT_UUID_ENABLED", False)),
    # SHORT_UUID_MIGRATE_EXISTING (hot, деф. False): ленивая НЕВИДИМАЯ миграция СУЩЕСТВУЮЩИХ
    # длинных device_id на короткий HEX12 vless-id НА НОДАХ, БЕЗ смены URL подписки. На /sub-
    # рефреше (fire-and-forget, в фоне) меняем id клиента на нодах длинный→HEX12 и пишем
    # devices.client_uuid; URL (device_id) остаётся длинным до ручного «Обновить ключ». Клиент
    # ничего не замечает (нода — источник правды, /sub отдаёт её id). Мульти-юзер (user_count>1):
    # старый длинный id держим живым под email(old). OFF → миграция не запускается (kill-switch).
    # Включать ПОСЛЕ SHORT_UUID_ENABLED, когда проверено, что ноды принимают короткий id.
    # См. stores/short_uuid.py, device_service.migrate_node_uuid.
    "SHORT_UUID_MIGRATE_EXISTING": lambda: _bs.get_bool("SHORT_UUID_MIGRATE_EXISTING", _env_bool("SHORT_UUID_MIGRATE_EXISTING", False)),
    # URL'ы
    "CABINET_BASE_URL":       _hot_cabinet_base_url,
    "FALLBACK_CABINET_URL":   lambda: _bs.get_str("FALLBACK_CABINET_URL", _env("FALLBACK_CABINET_URL", "https://backup.sihavpn.ru/cabinet")),
    "CHANNEL_URL":            lambda: _bs.get_str("CHANNEL_URL", _env("CHANNEL_URL", "https://t.me/SihaVPN_news")),
    "SUPPORT_URL":            lambda: _bs.get_str("SUPPORT_URL", _env("SUPPORT_URL", "https://t.me/@sihasupport_bot")),
    "SUPPORT_EMAIL":          lambda: _bs.get_str("SUPPORT_EMAIL", _env("SUPPORT_EMAIL", "support@sihavpn.site")),
    # Текст подсказки-бабла над кнопкой веб-чата поддержки (Ф2). Пусто → бабл не
    # показываем (только кнопка). Правится в Админка → Файлы → business_settings.
    "SUPPORT_WEB_NUDGE_TEXT": lambda: _bs.get_str("SUPPORT_WEB_NUDGE_TEXT", _env("SUPPORT_WEB_NUDGE_TEXT", "Есть вопрос? Напишите нам 👋")),
    # Префикс ответа владельца в TG-ЛС, когда последнее сообщение клиента было из
    # ВЕБА (в TG его нет) — чтобы клиент понял контекст. Пусто → без префикса.
    "SUPPORT_TG_WEB_REPLY_PREFIX": lambda: _bs.get_str("SUPPORT_TG_WEB_REPLY_PREFIX", _env("SUPPORT_TG_WEB_REPLY_PREFIX", "💬 Ответ на ваше сообщение с сайта:")),
    # Ретеншн архива поддержки (Ф3): через сколько дней sweep удаляет топик треда в
    # ГЛАВНОМ форуме владельца и закрывает тред. 0 = хранить вечно (дефолт — под
    # будущую ИИ-первую линию). Операторские топики и так удаляются при закрытии сессии.
    "SUPPORT_ARCHIVE_TTL_DAYS": lambda: _bs.get_int("SUPPORT_ARCHIVE_TTL_DAYS", _env_int("SUPPORT_ARCHIVE_TTL_DAYS", 0)),
    # Операторы поддержки (Ф3) — НЕ секреты, правятся в Админка → Файлы →
    # business_settings.json (бот читает при старте → после правки restart sihasupport).
    "SUPPORT_OPERATORS_ENABLED":    lambda: _bs.get_bool("SUPPORT_OPERATORS_ENABLED", _env_bool("SUPPORT_OPERATORS_ENABLED", False)),
    "SUPPORT_OPERATOR_MAX_SLOTS":   lambda: _bs.get_int("SUPPORT_OPERATOR_MAX_SLOTS", _env_int("SUPPORT_OPERATOR_MAX_SLOTS", 5)),
    "SUPPORT_SESSION_IDLE_HOURS":   lambda: _bs.get_int("SUPPORT_SESSION_IDLE_HOURS", _env_int("SUPPORT_SESSION_IDLE_HOURS", 12)),
    "SUPPORT_SESSION_GAP_HOURS":    lambda: _bs.get_int("SUPPORT_SESSION_GAP_HOURS", _env_int("SUPPORT_SESSION_GAP_HOURS", 12)),
    "SUPPORT_DISPATCH_FIRST_K":     lambda: _bs.get_int("SUPPORT_DISPATCH_FIRST_K", _env_int("SUPPORT_DISPATCH_FIRST_K", 1)),
    "SUPPORT_DISPATCH_ESCALATE_MIN": lambda: _bs.get_int("SUPPORT_DISPATCH_ESCALATE_MIN", _env_int("SUPPORT_DISPATCH_ESCALATE_MIN", 3)),
    "SUPPORT_SWEEP_INTERVAL_SEC":   lambda: _bs.get_int("SUPPORT_SWEEP_INTERVAL_SEC", _env_int("SUPPORT_SWEEP_INTERVAL_SEC", 480)),
    # Нудж клиенту «вам ответили в поддержке» / «обращение закрыто»: если бот
    # поддержки не доставил (не запущен/заблокирован) и привязан ТГ — шлём в ВПН-бот;
    # веб-клиенту — колокольчик (браузер-тост). Анти-спам: один на период непрочитанного.
    "SUPPORT_REPLY_NUDGE_ENABLED":  lambda: _bs.get_bool("SUPPORT_REPLY_NUDGE_ENABLED", _env_bool("SUPPORT_REPLY_NUDGE_ENABLED", True)),
    # Веб-аплоад файлов в чат поддержки (Ф2). Хранилище — Telegram (у нас только
    # file_id); показ — прокси /api/support/file через SUPPORT_BOT_TOKEN (нужен в
    # юните sihaweb). Лимиты в МБ: картинки/файлы 5, видео 20 (≤ лимита скачивания
    # ботом getFile — 20МБ). Правятся в Админка → Файлы → business_settings.
    "SUPPORT_WEB_UPLOAD_ENABLED":   lambda: _bs.get_bool("SUPPORT_WEB_UPLOAD_ENABLED", _env_bool("SUPPORT_WEB_UPLOAD_ENABLED", True)),
    "SUPPORT_UPLOAD_MAX_IMAGE_MB":  lambda: _bs.get_int("SUPPORT_UPLOAD_MAX_IMAGE_MB", _env_int("SUPPORT_UPLOAD_MAX_IMAGE_MB", 5)),
    "SUPPORT_UPLOAD_MAX_FILE_MB":   lambda: _bs.get_int("SUPPORT_UPLOAD_MAX_FILE_MB", _env_int("SUPPORT_UPLOAD_MAX_FILE_MB", 5)),
    "SUPPORT_UPLOAD_MAX_VIDEO_MB":  lambda: _bs.get_int("SUPPORT_UPLOAD_MAX_VIDEO_MB", _env_int("SUPPORT_UPLOAD_MAX_VIDEO_MB", 20)),
    "BOT_URL":                lambda: _bs.get_str("BOT_URL", _env("BOT_URL")) or _HOT_KEYS["SUPPORT_URL"](),
    "SUB_WEB_PAGE_URL":       lambda: _bs.get_str("SUB_WEB_PAGE_URL", _env("SUB_WEB_PAGE_URL")) or _hot_cabinet_base_url(),
    "REFERRAL_URL_TEMPLATE":  lambda: f"{_hot_cabinet_base_url()}/?ref={{user_short}}",
    "PLATEGA_RETURN_URL":     lambda: _env("PLATEGA_RETURN_URL", f"{_hot_cabinet_base_url()}/payment/success"),
    "PLATEGA_FAILED_URL":     lambda: _env("PLATEGA_FAILED_URL", f"{_hot_cabinet_base_url()}/payment/failed"),
    # Алерт владельцу при сбое создания платежа (клиенты не могут пополнить) + «восстановлено».
    # Вебхук Platega пришёл на транзакцию, которой нет в `payments` (ответ
    # create_payment до нас не дошёл) → восстановить запись из самого вебхука,
    # иначе ОПЛАЧЕННЫЙ платёж не начислится. False → прежнее поведение (200 и мимо).
    # Реестр методов оплаты (метод × провайдер) — JSON-список, см.
    # stores/payments.parse_methods. Пусто → метод выбирается на форме
    # провайдера (прежнее поведение). Правится в Админка → Файлы.
    # Кому показывать выбор метода: пусто=никому, "all"=всем, иначе список user_id
    # через запятую (обкатка на себе перед раскаткой).
    "PAYMENT_METHOD_PICKER_USERS":     lambda: _bs.get_str("PAYMENT_METHOD_PICKER_USERS", _env("PAYMENT_METHOD_PICKER_USERS", "")),
    # Писать КАЖДЫЙ входящий вебхук провайдера в «Журнал ошибок» админки
    # (принятый — info, отклонённый — warning). Нужен, чтобы отвечать на
    # «вебхук вообще приходил?» без SSH; выключить, когда отладка окончена.
    # ── Бот v2 (оферта, экран оплаты, баннер) ──
    # Кому уже показывать новый бот: пусто=никому (прежний бот), "all"=всем,
    # иначе список id через запятую — ПОДХОДИТ И tg_id, И user_id
    # (utils.rollout_on): владелец обкатывает на своём аккаунте.
    "BOT_V2_USERS":                    lambda: _bs.get_str("BOT_V2_USERS", _env("BOT_V2_USERS", "")),
    # Показывать ли новым юзерам оферту с «Принимаю» ДО создания аккаунта
    # (действует только внутри гейта BOT_V2_USERS).
    "BOT_OFFER_ENABLED":               lambda: _bs.get_bool("BOT_OFFER_ENABLED", _env_bool("BOT_OFFER_ENABLED", True)),
    # Баннер приветствия: ссылка на png/gif/mp4 (https://… или /media/…);
    # пусто → наш бренд-баннер /api/brand/bot-banner.mp4, `off` → без картинки.
    "BOT_WELCOME_BANNER":              lambda: _bs.get_str("BOT_WELCOME_BANNER", _env("BOT_WELCOME_BANNER", "")),
    # Нижняя reply-клавиатура в боте v2 — только «Главное меню».
    "BOT_MENU_HOME_ONLY":              lambda: _bs.get_bool("BOT_MENU_HOME_ONLY", _env_bool("BOT_MENU_HOME_ONLY", True)),
    # Чем ставить нижнюю reply-клавиатуру в боте v2 (экраны там инлайновые):
    # message — служебное сообщение остаётся (как вне v2, дефолт), silent — сразу
    # удаляется (кнопка не успевает появиться), off — не ставить.
    "BOT_MENU_KEYBOARD_V2":            lambda: _bs.get_str("BOT_MENU_KEYBOARD_V2", _env("BOT_MENU_KEYBOARD_V2", "message")),
    # Кнопка «📖 Инструкция» в главном меню — ТОЛЬКО у бота v2 (в bot_buttons
    # её нет, дописывается синтетически: bot_content.with_instruction_rows).
    "BOT_INSTRUCTION_BUTTON":          lambda: _bs.get_bool("BOT_INSTRUCTION_BUTTON", _env_bool("BOT_INSTRUCTION_BUTTON", True)),
    # Бот v2: при добавлении подписки сперва предложить СУЩЕСТВУЮЩУЮ (свободное
    # место в подписке того же тарифа) либо докупку места вместо второй подписки.
    # Решение клиента — кнопкой «Всё равно новую» (не блокируем).
    "BOT_ADD_SUGGEST_EXISTING":        lambda: _bs.get_bool("BOT_ADD_SUGGEST_EXISTING", _env_bool("BOT_ADD_SUGGEST_EXISTING", True)),
    # Картинка/видео НА ЭКРАНАХ меню бота (JSON-карта «экран → адрес»).
    # Пусто/нет ключа экрана → наш бренд-баннер (как у приветствия); `off` →
    # экран без медиа. Ключ `*` задаёт правило для ВСЕХ экранов, поэтому
    # {"*":"off"} = выключить медиа-экраны целиком (kill-switch без деплоя).
    # Ключи экранов — имена action'ов: main_menu, balance, devices, plans,
    # instruction, help, rules, support_contacts, invite_friend, bonus_subscribe.
    # Пример: {"main_menu":"/media/pay/menu.png","balance":"off"}
    "BOT_SCREEN_MEDIA":                lambda: _bs.get_str("BOT_SCREEN_MEDIA", _env("BOT_SCREEN_MEDIA", "")),
    # Сколько минут жива кнопка «Оплатить», если провайдер не прислал свой срок.
    "BOT_PAY_EXPIRE_MIN":              lambda: _bs.get_int("BOT_PAY_EXPIRE_MIN", _env_int("BOT_PAY_EXPIRE_MIN", 15)),
    "PAYMENT_WEBHOOK_LOG_ENABLED":     lambda: _bs.get_bool("PAYMENT_WEBHOOK_LOG_ENABLED", _env_bool("PAYMENT_WEBHOOK_LOG_ENABLED", True)),
    "PAYMENT_WEBHOOK_SELFHEAL_ENABLED": lambda: _bs.get_bool("PAYMENT_WEBHOOK_SELFHEAL_ENABLED", _env_bool("PAYMENT_WEBHOOK_SELFHEAL_ENABLED", True)),
    "PAYMENT_FAIL_ALERT_ENABLED":      lambda: _bs.get_bool("PAYMENT_FAIL_ALERT_ENABLED", _env_bool("PAYMENT_FAIL_ALERT_ENABLED", True)),
    "PAYMENT_FAIL_ALERT_THROTTLE_MIN": lambda: _bs.get_int("PAYMENT_FAIL_ALERT_THROTTLE_MIN", _env_int("PAYMENT_FAIL_ALERT_THROTTLE_MIN", 15)),
    # Адрес API Platega. HOT: их домены блокирует ТСПУ, резервный меняется без деплоя
    # (ноя-2026: app.platega.io → api.payplatform.cc). Менять в Админка → Файлы.
    "PLATEGA_BASE_URL":       lambda: (_bs.get_str("PLATEGA_BASE_URL", _env("PLATEGA_BASE_URL", "https://app.platega.io")) or "").rstrip("/"),
    "LAVA_BASE_URL":          lambda: (_bs.get_str("LAVA_BASE_URL", _env("LAVA_BASE_URL", "https://api.lava.ru")) or "").rstrip("/"),
    # Срок жизни счёта LAVA в минутах (их дефолт — 5 часов). Держим в пределах
    # окна авто-реконсайла pending (PAYMENT_RECONCILE_WINDOW_MIN=40), иначе
    # неоплаченный счёт висит pending до ручной синхронизации. 0 = их дефолт.
    # Куда провайдер шлёт вебхуки. Пусто → CABINET_BASE_URL (домен ЛК), но он
    # может указывать на зарубежные edge-ноды: тогда сюда ставим адрес, который
    # ведёт ПРЯМО на мастер (напр. www-домен), без деплоя.
    "PAYMENT_WEBHOOK_BASE_URL": lambda: (_bs.get_str("PAYMENT_WEBHOOK_BASE_URL", _env("PAYMENT_WEBHOOK_BASE_URL", "")) or "").rstrip("/"),
    "LAVA_INVOICE_EXPIRE_MIN": lambda: _bs.get_int("LAVA_INVOICE_EXPIRE_MIN", _env_int("LAVA_INVOICE_EXPIRE_MIN", 15)),
    # Платёж не создался из-за СЕТИ → следующий запрос идёт через прокси-ноду
    # (PROXY_POOL/PROXY_URL) ещё PAYMENT_PROXY_STICKY_MIN минут; успех по прямому пути
    # метку снимает. Деф. True — без прокси клиенты просто не могут пополнить.
    "PAYMENT_PROXY_FALLBACK_ENABLED": lambda: _bs.get_bool("PAYMENT_PROXY_FALLBACK_ENABLED", _env_bool("PAYMENT_PROXY_FALLBACK_ENABLED", True)),
    "PAYMENT_PROXY_STICKY_MIN":       lambda: _bs.get_int("PAYMENT_PROXY_STICKY_MIN", _env_int("PAYMENT_PROXY_STICKY_MIN", 30)),
    # Пул прокси-нод (см. блок у PROXY_URL). Деф. False → PROXY_URL как раньше.
    "PROXY_POOL_ENABLED":        lambda: _bs.get_bool("PROXY_POOL_ENABLED", _env_bool("PROXY_POOL_ENABLED", False)),
    "PROXY_POOL_BAD_TTL_SEC":    lambda: _bs.get_int("PROXY_POOL_BAD_TTL_SEC", _env_int("PROXY_POOL_BAD_TTL_SEC", 600)),
    "PROXY_POOL_REFRESH_SEC":    lambda: _bs.get_int("PROXY_POOL_REFRESH_SEC", _env_int("PROXY_POOL_REFRESH_SEC", 60)),
    "PROXY_POOL_PROBE_URL":      lambda: _bs.get_str("PROXY_POOL_PROBE_URL", _env("PROXY_POOL_PROBE_URL", "https://api.telegram.org")),
    "PROXY_POOL_PROBE_TIMEOUT_SEC": lambda: _bs.get_int("PROXY_POOL_PROBE_TIMEOUT_SEC", _env_int("PROXY_POOL_PROBE_TIMEOUT_SEC", 6)),
    "PROXY_POOL_PROBE_MAX":      lambda: _bs.get_int("PROXY_POOL_PROBE_MAX", _env_int("PROXY_POOL_PROBE_MAX", 4)),
    # Сторож прокси-ноды у ботов (bot/tg_session.py): getMe раз в N секунд, две неудачи
    # подряд → нода помечается плохой и сессия переезжает на другую. 0 = выключить.
    "BOT_PROXY_WATCH_SEC":       lambda: _bs.get_int("BOT_PROXY_WATCH_SEC", _env_int("BOT_PROXY_WATCH_SEC", 120)),
    # Алерт о ТИХОЙ деградации панели 3x-ui (`stores/node_alerts`): панель отвечает
    # «record not found» на существующих клиентов → /sub молча отдаёт подписку без этой
    # ноды. Порог — РАЗНЫЕ клиенты за окно (один мог ретраить сам).
    # Топики админ-форума под НАШИ бизнес-алерты (0 → фолбэк на ALERTS_TOPIC_CRIT → General).
    "ALERTS_TOPIC_CHARGEBACK":   lambda: _bs.get_int("ALERTS_TOPIC_CHARGEBACK", _env_int("ALERTS_TOPIC_CHARGEBACK", 0)),
    "ALERTS_TOPIC_ANTIFRAUD":    lambda: _bs.get_int("ALERTS_TOPIC_ANTIFRAUD", _env_int("ALERTS_TOPIC_ANTIFRAUD", 0)),
    "ALERTS_TOPIC_PAYMENTS":     lambda: _bs.get_int("ALERTS_TOPIC_PAYMENTS", _env_int("ALERTS_TOPIC_PAYMENTS", 0)),
    "ALERTS_TOPIC_NODES":        lambda: _bs.get_int("ALERTS_TOPIC_NODES", _env_int("ALERTS_TOPIC_NODES", 0)),
    "PANEL_DEGRADED_ALERT_ENABLED": lambda: _bs.get_bool("PANEL_DEGRADED_ALERT_ENABLED", _env_bool("PANEL_DEGRADED_ALERT_ENABLED", True)),
    "PANEL_DEGRADED_WINDOW_MIN":    lambda: _bs.get_int("PANEL_DEGRADED_WINDOW_MIN", _env_int("PANEL_DEGRADED_WINDOW_MIN", 5)),
    "PANEL_DEGRADED_MIN_CLIENTS":   lambda: _bs.get_int("PANEL_DEGRADED_MIN_CLIENTS", _env_int("PANEL_DEGRADED_MIN_CLIENTS", 3)),
    "PANEL_DEGRADED_THROTTLE_MIN":  lambda: _bs.get_int("PANEL_DEGRADED_THROTTLE_MIN", _env_int("PANEL_DEGRADED_THROTTLE_MIN", 15)),
    # Reconcile сверяет не только ПРИСУТСТВИЕ клиента на ноде, но и его состояние
    # enable/disable: не долетевший `disable` оставлял приостановленного клиента
    # работать («на ноде 100+ активных, а подписок столько нет»), не долетевший
    # `enable` — ломал VPN оплаченной подписке.
    "RECONCILE_ENABLE_SYNC": lambda: _bs.get_bool("RECONCILE_ENABLE_SYNC", _env_bool("RECONCILE_ENABLE_SYNC", True)),
    # Ночной профилактический рестарт x-ui на нодах — ПО ОЧЕРЕДИ, с паузой между
    # нодами (одновременный рестарт оборвал бы VPN у всех клиентов разом). Лечит
    # тихую деградацию панели до того, как клиент напишет в поддержку.
    "NODE_NIGHTLY_RESTART_ENABLED": lambda: _bs.get_bool("NODE_NIGHTLY_RESTART_ENABLED", _env_bool("NODE_NIGHTLY_RESTART_ENABLED", False)),
    "NODE_NIGHTLY_RESTART_GAP_SEC": lambda: _bs.get_int("NODE_NIGHTLY_RESTART_GAP_SEC", _env_int("NODE_NIGHTLY_RESTART_GAP_SEC", 60)),
    # Весь ночной прогон должен уложиться в это окно: размер группы подбирается под него
    # (80 нод по одной в минуту = 80 минут — слишком долго).
    # Напоминания о неактивированной подписке (день 1/3/7) — hot, деф. выкл (dry-run).
    # Удаление на 9-й день — РАЗРУШИТЕЛЬНОЕ, поэтому его гейт живёт в .env
    # (PENDING_ACTIVATION_DELETE_ENABLED, как AUTO_DELETE_*): осознанный рестарт.
    "NOTIFY_PENDING_ACTIVATION_ENABLED": lambda: _bs.get_bool("NOTIFY_PENDING_ACTIVATION_ENABLED", _env_bool("NOTIFY_PENDING_ACTIVATION_ENABLED", False)),
    "PENDING_ACTIVATION_NUDGE_DAYS": lambda: _bs.get_str("PENDING_ACTIVATION_NUDGE_DAYS", _env("PENDING_ACTIVATION_NUDGE_DAYS", "1,3,7")),
    "PENDING_ACTIVATION_DELETE_DAYS": lambda: _bs.get_int("PENDING_ACTIVATION_DELETE_DAYS", _env_int("PENDING_ACTIVATION_DELETE_DAYS", 9)),
    # ЧАСОВАЯ дорожка напоминаний — ТОЛЬКО бот v2 (раздельное версионирование):
    # 2/12/24 ч после создания подписки. Воркер теперь просыпается каждый час,
    # но ДНЕВНЫЕ напоминания (всем остальным) и удаление по-прежнему делаются
    # один раз в сутки — в час `PENDING_ACTIVATION_DAILY_HOUR` (прежние 11:25),
    # поэтому для обычных юзеров поведение байт-в-байт прежнее.
    "PENDING_ACTIVATION_NUDGE_HOURS": lambda: _bs.get_str("PENDING_ACTIVATION_NUDGE_HOURS", _env("PENDING_ACTIVATION_NUDGE_HOURS", "2,12,24")),
    "PENDING_ACTIVATION_DAILY_HOUR": lambda: _bs.get_int("PENDING_ACTIVATION_DAILY_HOUR", _env_int("PENDING_ACTIVATION_DAILY_HOUR", 11)),
    # Напоминание «в подписке на N человек есть свободные места» (24/36/72 ч
    # после активации) — тот же почасовой воркер, ТОЛЬКО бот v2. Деф. выкл
    # (dry-run), как у прочих нотификаторов.
    "NOTIFY_FREE_SLOTS_ENABLED": lambda: _bs.get_bool("NOTIFY_FREE_SLOTS_ENABLED", _env_bool("NOTIFY_FREE_SLOTS_ENABLED", False)),
    "FREE_SLOTS_NUDGE_HOURS": lambda: _bs.get_str("FREE_SLOTS_NUDGE_HOURS", _env("FREE_SLOTS_NUDGE_HOURS", "24,36,72")),
    # Удаление забытой подписки. По просьбе владельца тумблер ЗДЕСЬ (Админка → Файлы),
    # а не в .env как прочие разрушительные гейты. Предохранитель вместо рестарта —
    # `PENDING_ACTIVATION_DELETE_MAX_PER_RUN`: за один прогон (раз в сутки) удаляем не
    # больше N, поэтому случайно включённый тумблер не снесёт всё разом.
    "PENDING_ACTIVATION_DELETE_ENABLED": lambda: _bs.get_bool("PENDING_ACTIVATION_DELETE_ENABLED", _env_bool("PENDING_ACTIVATION_DELETE_ENABLED", False)),
    "PENDING_ACTIVATION_DELETE_MAX_PER_RUN": lambda: _bs.get_int("PENDING_ACTIVATION_DELETE_MAX_PER_RUN", _env_int("PENDING_ACTIVATION_DELETE_MAX_PER_RUN", 20)),
    "NODE_NIGHTLY_RESTART_WINDOW_MIN": lambda: _bs.get_int("NODE_NIGHTLY_RESTART_WINDOW_MIN", _env_int("NODE_NIGHTLY_RESTART_WINDOW_MIN", 60)),
    # Окно обслуживания /sub: сколько держать «отдаём только кэш» ДО первой группы и
    # ПОСЛЕ последней (панели в это время перезапускаются).
    "NODE_NIGHTLY_RESTART_LEAD_SEC": lambda: _bs.get_int("NODE_NIGHTLY_RESTART_LEAD_SEC", _env_int("NODE_NIGHTLY_RESTART_LEAD_SEC", 60)),
    "NODE_NIGHTLY_RESTART_TAIL_SEC": lambda: _bs.get_int("NODE_NIGHTLY_RESTART_TAIL_SEC", _env_int("NODE_NIGHTLY_RESTART_TAIL_SEC", 300)),
    # Тарифы и бонусы
    "PRICE_PER_DEVICE":            lambda: _bs.get_float("PRICE_PER_DEVICE", _env_float("PRICE_PER_DEVICE", 3.33)),
    "DEFAULT_DEVICE_IP_LIMIT":     lambda: _bs.get_int("DEFAULT_DEVICE_IP_LIMIT", _env_int("DEFAULT_DEVICE_IP_LIMIT", 1)),
    # Сколько HWID-слотов («устройств») даёт ПОДНЕВНАЯ подписка по умолчанию —
    # МИНИМУМ поверх купленных мест (`devices.user_count`), не требующий оплаты
    # тира. 1 = прежнее поведение (одно устройство на подписку), 2 = «подневная
    # подписка на двоих» (дек-2026, правило владельца). У МЕСЯЧНЫХ тарифов НЕ
    # применяется (там число мест — платный тир сетки цен); отдельному тарифу
    # минимум задаётся в его карточке (`plans.device_slots`, важнее этого ключа).
    # Решение — чистая `hwid_connections.cap_for` (тест=бой).
    "DAILY_DEVICE_SLOTS":          lambda: _bs.get_int("DAILY_DEVICE_SLOTS", _env_int("DAILY_DEVICE_SLOTS", 1)),
    "BONUS_SUBSCRIBE":             lambda: _bs.get_float("BONUS_SUBSCRIBE", _env_float("BONUS_SUBSCRIBE", 25.0)),
    "BONUS_EMAIL_REGISTRATION":    lambda: _bs.get_float("BONUS_EMAIL_REGISTRATION", _env_float("BONUS_EMAIL_REGISTRATION", 5.0)),
    "BONUS_SUBSCRIBE_PROMO":       lambda: _bs.get_float("BONUS_SUBSCRIBE_PROMO", _env_float("BONUS_SUBSCRIBE_PROMO", 100.0)),
    "MIN_TOPUP_AMOUNT":            lambda: _bs.get_float("MIN_TOPUP_AMOUNT", _env_float("MIN_TOPUP_AMOUNT", 50.0)),
    "MIN_REFUND_AMOUNT":           lambda: _bs.get_float("MIN_REFUND_AMOUNT", _env_float("MIN_REFUND_AMOUNT", 100.0)),
    "MAX_MAIN_BALANCE":            lambda: _bs.get_float("MAX_MAIN_BALANCE", _env_float("MAX_MAIN_BALANCE", 400.0)),
    "REFUND_COMMISSION_PERCENT":   lambda: _bs.get_float("REFUND_COMMISSION_PERCENT", _env_float("REFUND_COMMISSION_PERCENT", 5.0)),
    # Возврат средств через самообслуживание. По умолчанию ВЫКЛ — возвраты
    # оформляются через техподдержку. Включается в админке (business_settings).
    "REFUND_ENABLED":              lambda: _bs.get_bool("REFUND_ENABLED", _env_bool("REFUND_ENABLED", False)),
    "REFERRAL_DAILY_CAP":          lambda: _bs.get_int("REFERRAL_DAILY_CAP", _env_int("REFERRAL_DAILY_CAP", 20)),
    # PROMO_MODE — теперь ПРОИЗВОДНОЕ от BONUS_MODE (back-compat): True ⟺ режим 'cpa'.
    # Все прежние call-sites (`if config.PROMO_MODE` → CPA-схема) работают без правок:
    # revshare/sub_trial → PROMO_MODE=False (revshare-путь). См. resolve_bonus_mode ниже.
    "PROMO_MODE":                  lambda: resolve_bonus_mode(
        _bs.get_str("BONUS_MODE", _env("BONUS_MODE", "")),
        _bs.get_bool("PROMO_MODE", _env_bool("PROMO_MODE", False))) == "cpa",
    "CPA_FIRST_DEVICE_BONUS_RUB":  lambda: _bs.get_float("CPA_FIRST_DEVICE_BONUS_RUB", _env_float("CPA_FIRST_DEVICE_BONUS_RUB", 50.0)),
    "CPA_FIRST_TOPUP_BONUS_RUB":   lambda: _bs.get_float("CPA_FIRST_TOPUP_BONUS_RUB", _env_float("CPA_FIRST_TOPUP_BONUS_RUB", 50.0)),
    "CPA_FIRST_TOPUP_THRESHOLD_RUB": lambda: _bs.get_float("CPA_FIRST_TOPUP_THRESHOLD_RUB", _env_float("CPA_FIRST_TOPUP_THRESHOLD_RUB", 50.0)),
    "REFERRAL_REVSHARE_PERCENT":   lambda: _bs.get_float("REFERRAL_REVSHARE_PERCENT", _env_float("REFERRAL_REVSHARE_PERCENT", 10.0)),
    "REFERRAL_PERCENT":            lambda: _bs.get_float("REFERRAL_PERCENT", _env_float("REFERRAL_PERCENT", _HOT_KEYS["REFERRAL_REVSHARE_PERCENT"]())),
    "REFERRAL_FIRST_TOPUP_BONUS_RUB":     lambda: _bs.get_float("REFERRAL_FIRST_TOPUP_BONUS_RUB", _env_float("REFERRAL_FIRST_TOPUP_BONUS_RUB", _HOT_KEYS["CPA_FIRST_TOPUP_BONUS_RUB"]())),
    "REFERRAL_FIRST_TOPUP_THRESHOLD_RUB": lambda: _bs.get_float("REFERRAL_FIRST_TOPUP_THRESHOLD_RUB", _env_float("REFERRAL_FIRST_TOPUP_THRESHOLD_RUB", _HOT_KEYS["CPA_FIRST_TOPUP_THRESHOLD_RUB"]())),
    # Партнёрка: окно отката = задержка конвертации pending→USDT (дней). Динамически
    # правится в business_settings.json. Дольше → больше защита от возвратов, но партнёр
    # дольше ждёт разблокировки.
    "PARTNER_CONVERT_DELAY_DAYS":  lambda: _bs.get_int("PARTNER_CONVERT_DELAY_DAYS", _env_int("PARTNER_CONVERT_DELAY_DAYS", 3)),
    # Партнёрка: комиссия вывода USDT по сети (партнёр платит из своей суммы). Гейт net>0.
    "WITHDRAW_COMMISSION_TON":     lambda: _bs.get_float("WITHDRAW_COMMISSION_TON", _env_float("WITHDRAW_COMMISSION_TON", 1.0)),
    "WITHDRAW_COMMISSION_BEP20":   lambda: _bs.get_float("WITHDRAW_COMMISSION_BEP20", _env_float("WITHDRAW_COMMISSION_BEP20", 1.0)),
    "WITHDRAW_COMMISSION_TRC20":   lambda: _bs.get_float("WITHDRAW_COMMISSION_TRC20", _env_float("WITHDRAW_COMMISSION_TRC20", 2.0)),
    "WITHDRAW_COMMISSION_ERC20":   lambda: _bs.get_float("WITHDRAW_COMMISSION_ERC20", _env_float("WITHDRAW_COMMISSION_ERC20", 2.0)),
    "WITHDRAW_MANUAL_ETA_DAYS":    lambda: _bs.get_int("WITHDRAW_MANUAL_ETA_DAYS", _env_int("WITHDRAW_MANUAL_ETA_DAYS", 3)),
    # Партнёрский промокод: бесплатная подписка активировавшему (дни + тариф).
    "PARTNER_PROMO_SUB_DAYS":      lambda: _bs.get_int("PARTNER_PROMO_SUB_DAYS", _env_int("PARTNER_PROMO_SUB_DAYS", 3)),
    "PARTNER_PROMO_PLAN_ID":       lambda: _bs.get_int("PARTNER_PROMO_PLAN_ID", _env_int("PARTNER_PROMO_PLAN_ID", 0)),
    # Лимит промокодов на одного партнёра (самообслуживание в боте/ЛК; антиспам).
    "PARTNER_MAX_CODES":           lambda: _bs.get_int("PARTNER_MAX_CODES", _env_int("PARTNER_MAX_CODES", 5)),
    # 3-й бонус-режим (пробный доступ): дни + тариф + режим + go-live datetime.
    "BONUS_MODE":                  lambda: _bs.get_str("BONUS_MODE", _env("BONUS_MODE", "")),
    "MODE3_TRIAL_SUB_DAYS":        lambda: _bs.get_int("MODE3_TRIAL_SUB_DAYS", _env_int("MODE3_TRIAL_SUB_DAYS", 1)),
    "MODE3_TRIAL_PLAN_ID":         lambda: _bs.get_int("MODE3_TRIAL_PLAN_ID", _env_int("MODE3_TRIAL_PLAN_ID", 0)),
    "MODE3_TRIAL_SINCE":           lambda: _bs.get_str("MODE3_TRIAL_SINCE", _env("MODE3_TRIAL_SINCE", "")),
    # Sub / sessions
    "SUB_JSON_LOGLEVEL":           lambda: _bs.get_str("SUB_JSON_LOGLEVEL", _env("SUB_JSON_LOGLEVEL", "none")),
    # Routing-набор для контейнеров ОБХОДА (АВТО-дубли / СВОБОДА / origin-CDN /
    # «Тестирование»): core/routing_<ref>.json. Пусто → общий routing.json
    # (паритет). Так у обхода свои ProxySites/DirectSites, не задевая обычные
    # контейнеры (напр. googleplay в direct у обычных, но не у обхода).
    "BYPASS_ROUTING_REF":         lambda: (_bs.get_str("BYPASS_ROUTING_REF", _env("BYPASS_ROUTING_REF", "")) or "").strip(),
    "SUB_JSON_BALANCER_STRATEGY":  lambda: _bs.get_str("SUB_JSON_BALANCER_STRATEGY", _env("SUB_JSON_BALANCER_STRATEGY", "leastLoad")),
    "SUB_JSON_DECOY_REALITY":      lambda: _bs.get_bool("SUB_JSON_DECOY_REALITY", _env_bool("SUB_JSON_DECOY_REALITY", False)),
    # SUB_JSON_BLOCK_QUIC — глушить QUIC (UDP/443) для ПРОКСИРУЕМЫХ доменов в
    # JSON-подписке: приложение уходит на TCP через туннель (ws/grpc → нужная
    # локация). Фикс «Gemini/Google: недоступно в вашей стране» на форк-клиентах
    # (INCY пускал QUIC мимо туннеля → Google видел реальный IP; HAPP глушит сам).
    # Дефолт True. HOT-reload. Скоуп — только ProxySites/ProxyIp (direct-домены не
    # трогаем). Сам транспорт hysteria (UDP) не затрагивается (это правило для
    # проксируемого трафика приложений, не для аутбаунда).
    "SUB_JSON_BLOCK_QUIC":         lambda: _bs.get_bool("SUB_JSON_BLOCK_QUIC", _env_bool("SUB_JSON_BLOCK_QUIC", True)),
    # SUB_JSON_XHTTP_KEEPALIVE — в JSON-подписке xhttp-outbound получает
    # packet-up + xmux(hKeepAlivePeriod)+sc* (1:1 с рабочим per-connection
    # конфигом ноды). Дефолт True: «чинит» xhttp (раньше шёл голым {path,host} →
    # mode=auto без keepalive → idle-обрыв, HAPP переподключался). OFF = прежнее
    # голое поведение (мгновенный откат). HOT-reload через админку/business_settings.
    "SUB_JSON_XHTTP_KEEPALIVE":    lambda: _bs.get_bool("SUB_JSON_XHTTP_KEEPALIVE", _env_bool("SUB_JSON_XHTTP_KEEPALIVE", True)),
    # SUB_JSON_XHTTP_FROM_LINK — в JSON-подписке xhttp-outbound берёт `extra`/`mode`
    # из ПАНЕЛЬНОЙ ссылки (т.е. из реального xhttpSettings НОДЫ, как его упаковал 3x-ui),
    # а НЕ из зашитого скелета `_XHTTP_PACKET_UP_KEEPALIVE`. Так правки packet-up на ноде
    # (xmux/scMaxEachPostBytes/uplinkHTTPMethod) доходят до JSON — как они уже доходят до
    # plain (та ссылка несёт `extra` всегда). Деф. FALSE = прежний скелет-конфиг. Ссылка без
    # `extra` (не-packet-up xhttp) → фолбэк на скелет. Клиентская правка инбаунда
    # (`_sihastream`) по-прежнему мерджится ПОВЕРХ. HOT-reload. См. xray_json._stream_settings.
    "SUB_JSON_FINALMASK_FROM_LINK":    lambda: _bs.get_bool("SUB_JSON_FINALMASK_FROM_LINK", _env_bool("SUB_JSON_FINALMASK_FROM_LINK", True)),
    "SUB_JSON_XHTTP_FROM_LINK":     lambda: _bs.get_bool("SUB_JSON_XHTTP_FROM_LINK", _env_bool("SUB_JSON_XHTTP_FROM_LINK", False)),
    # SUB_CONTAINER_OVERRIDE_ENABLED — редактируемый JSON скелета контейнера подписки:
    # владелец правит УНИВЕРСАЛЬНЫЕ (для всех клиентов) узлы — sniffing (вкл/destOverride/
    # routeOnly) в `inbounds`, `log`, `policy` — как JSON, без колонки на каждое поле.
    # Два уровня (deep-merge поверх авто-сборки): глобальный core/container.json (Файлы,
    # все контейнеры) → пер-пул server_pools.container_json (пулы подключений). Авто-части
    # (outbounds/dns/routing/observatory/remarks) защищены (whitelist inbounds/log/policy).
    # Деф. FALSE = прежний скелет (байт-в-байт). HOT-reload. См. xray_json.apply_container_override.
    "SUB_CONTAINER_OVERRIDE_ENABLED": lambda: _bs.get_bool("SUB_CONTAINER_OVERRIDE_ENABLED", _env_bool("SUB_CONTAINER_OVERRIDE_ENABLED", False)),
    # SUB_POOL_SPLIT_ENABLED — ПАРНЫЙ пул (pool_kind='split'): разделение трафика по
    # типу в ОДНОМ контейнере БЕЗ observatory/балансировщика — tcp → одно подключение
    # (напр. VLESS WS TLS), udp → другое (напр. Hysteria). Балансировщик выбирает
    # сервер по нагрузке (как пул подключений), а у выбранного сервера заданы ДВА
    # подключения (conn_type=UDP-сторона, conn_type2=TCP-сторона) — обе с ОДНОГО
    # сервера (один exit-IP). Деф. FALSE → split-пулы инертны (/sub их не тянет).
    # HOT-reload. См. xray_json.build_split_profile, web._pool_connection_profiles.
    "SUB_POOL_SPLIT_ENABLED": lambda: _bs.get_bool("SUB_POOL_SPLIT_ENABLED", _env_bool("SUB_POOL_SPLIT_ENABLED", False)),
    # SUB_SPLIT_PRIMARY_PROTO — какой протокол/сторона ПАРНОГО (split) пула идёт ПЕРВЫМ
    # (имя контейнера + outbounds[0], откуда INCY берёт имя/пинг). Значение: токен
    # протокола (напр. `hysteria`, `vless-ws`) ЛИБО сторона (`udp`/`tcp`). Применяется
    # ко ВСЕМ split-пулам. Fail-soft: протокол/сторона не найдены в паре → tcp-сторона
    # (прежнее поведение). Пусто (деф.) → tcp-сторона первой. HOT-reload. См.
    # pool_overrides.split_primary_is_udp, xray_json.build_split_profile.
    "SUB_SPLIT_PRIMARY_PROTO": lambda: _bs.get_str("SUB_SPLIT_PRIMARY_PROTO", _env("SUB_SPLIT_PRIMARY_PROTO", "")),
    # SUB_HYSTERIA_UDP_IDLE_TIMEOUT — таймаут простоя UDP-сессии в hysteria-outbound
    # (сек, xray-доки: диапазон 2–600, дефолт ядра 60). Раньше хардкодили 60 (минимум)
    # и перекрывали значение ноды → UDP-сессии (игры/голос) рвались по простою. Подняли
    # дефолт до 120; для игр можно 300. Клиенту (HAPP/v2raytun/INCY) одинаково. HOT-reload.
    "SUB_HYSTERIA_UDP_IDLE_TIMEOUT": lambda: _bs.get_int("SUB_HYSTERIA_UDP_IDLE_TIMEOUT", _env_int("SUB_HYSTERIA_UDP_IDLE_TIMEOUT", 120)),
    # SUB_SERVER_FETCH_BUDGET_SEC — потолок (сек) на синк+чтение ссылок клиента С
    # ОДНОЙ ноды при сборке подписки (get_client_links_*). Пер-сервер coroutine
    # оборачивается в asyncio.wait_for: нода, не уложившаяся в бюджет (панель
    # висит/медленная/пакетлосс), ДРОПается из этой выдачи (fail-soft, как
    # недоступный член тарифа — вернётся на следующем рефреше), а не блокирует
    # ВЕСЬ /sub до клиентского тайм-аута приложения (корень «таймаутов обновления
    # подписки»). Параллельные ноды → худший случай ≈ бюджет, а не N×сумма.
    # 0/отрицательное = выключить потолок (прежнее поведение, ждём любую ноду).
    # Дефолт 10с: здоровая панель отвечает за ~0.5–2с; потолок должен вмещать
    # пер-запросный read (6с, HTTP_TIMEOUT) + остальные вызовы, чтобы медленная-но-
    # живая дальняя нода (US/NL/FI) УСПЕВАЛА, а не дропалась (был 8с под 3с-таймаут).
    # HOT-reload — под ТСПУ/медленные ноды можно поднять без деплоя.
    "SUB_SERVER_FETCH_BUDGET_SEC": lambda: _bs.get_float("SUB_SERVER_FETCH_BUDGET_SEC", _env_float("SUB_SERVER_FETCH_BUDGET_SEC", 10.0)),
    # ── Таймауты HTTP к панели ноды (hot, вместо хардкода httpx.Timeout). CONNECT и READ
    # РАЗДЕЛЕНЫ намеренно: «мёртвая» (нереагирующая) дальняя панель НЕ устанавливает
    # TCP-соединение → отваливается по CONNECT; «живая-но-медленная» — соединяется быстро,
    # но долго отдаёт → ей нужен длинный READ. Дефолты = прежний хардкод (4/6), поведение
    # не меняется. Применяются ко ВСЕМ панель-вызовам (провижн/админ/sub).
    "XRAY_PANEL_CONNECT_TIMEOUT_SEC": lambda: _bs.get_float("XRAY_PANEL_CONNECT_TIMEOUT_SEC", _env_float("XRAY_PANEL_CONNECT_TIMEOUT_SEC", 4.0)),
    "XRAY_PANEL_READ_TIMEOUT_SEC":    lambda: _bs.get_float("XRAY_PANEL_READ_TIMEOUT_SEC", _env_float("XRAY_PANEL_READ_TIMEOUT_SEC", 6.0)),
    # SUB_LINKS_CONNECT_TIMEOUT_SEC — КОРОТКИЙ connect ТОЛЬКО для сборки /sub
    # (get_client_links_*): мёртвая дальняя панель (US/FI под ТСПУ на прямом порту)
    # отваливается за ~2с, а не 4с → /sub отдаёт живые ноды быстрее, упавшая дотянется
    # фоновой пересборкой (SWR) / на следующем рефреше. READ тот же (живая-но-медленная
    # нода дочитывается в рамках бюджета). Деф. 2.0. ≤0 → берём общий connect (без спец-среза).
    "SUB_LINKS_CONNECT_TIMEOUT_SEC":  lambda: _bs.get_float("SUB_LINKS_CONNECT_TIMEOUT_SEC", _env_float("SUB_LINKS_CONNECT_TIMEOUT_SEC", 2.0)),
    # ── Токены заведения нод (2.2): пути мастер-раздачи appaz-vpn. Админка их читает/
    # публикует. Перекрываются через business_settings (hot) — если у тебя другие пути.
    # База каталогов раздачи nginx (внутри — <base>/<TOKEN>/):
    "APPAZ_PUBLISH_DIR_BASE": lambda: _bs.get_str("APPAZ_PUBLISH_DIR_BASE", _env("APPAZ_PUBLISH_DIR_BASE", "/var/www/appaz-deploy")),
    # Как ноды видят раздачу (внутри — <base>/<TOKEN>/bootstrap.sh):
    "APPAZ_PUBLISH_BASE_URL": lambda: _bs.get_str("APPAZ_PUBLISH_BASE_URL", _env("APPAZ_PUBLISH_BASE_URL", "https://sihavpn.site/appaz-deploy")),
    # Клон монорепы на мастере, из которого публикуется appaz-vpn/ (REPO_DIR publish.sh):
    "APPAZ_REPO_DIR": lambda: _bs.get_str("APPAZ_REPO_DIR", _env("APPAZ_REPO_DIR", "/opt/vpn_billing/appaz-deploy")),
    # ── Раздача edge-домена на ноды (эпик разделения доменов/IP) ──
    # EDGE_MASTER_ADDR — СТАБИЛЬНЫЙ адрес мастера для proxy_pass в edge-блоке ноды.
    # ⚠️ НЕ roundRobin-домен (иначе нода проксирует сама в себя → петля), а master-only
    # хост/IP (напр. stability.sihavpn.site или IP мастера). Пусто → раздача запрещена.
    "EDGE_MASTER_ADDR": lambda: _bs.get_str("EDGE_MASTER_ADDR", _env("EDGE_MASTER_ADDR", "")),
    # Дефолт-шаблон каталога серта домена НА МАСТЕРЕ (certbot). Пер-домен можно
    # переопределить в карточке (edge_domains.master_cert_dir) — напр. суффикс -0001.
    "EDGE_CERT_MASTER_TMPL": lambda: _bs.get_str("EDGE_CERT_MASTER_TMPL", _env("EDGE_CERT_MASTER_TMPL", "/etc/letsencrypt/live/{domain}")),
    # EDGE_MASTER_IPS — публичные IP МАСТЕРА (список через запятую/пробел). Идут в
    # A-записи site/tg_app-доменов при «Заполнить из нод» (сам сайт/ЛК резолвится и
    # на мастер). Добавил новый IP у провайдера — впиши сюда (правится в Файлы, без
    # деплоя). Ноды берутся из таблицы servers (host); мастер сервером не является.
    "EDGE_MASTER_IPS": lambda: _bs.get_str("EDGE_MASTER_IPS", _env("EDGE_MASTER_IPS", "")),
    # MASTER_REAL_IP_AUTOSYNC_ENABLED (hot, деф. False) — бэкенд САМ пересобирает
    # master-nginx real_ip-сниппет (set_real_ip_from по IP активных нод) при
    # добавлении/удалении/правке сервера + кнопкой, и делает nginx -t + reload. Нужно,
    # чтобы запрос через ноду (edge-прокси) не ломал admin-whitelist (master видел бы
    # IP ноды). ⚠️ Требует: бэкенд на МАСТЕРЕ может писать MASTER_REAL_IP_CONF_PATH и
    # делать `systemctl reload nginx`. OFF → файл не трогаем (прежнее поведение).
    "MASTER_REAL_IP_AUTOSYNC_ENABLED": lambda: _bs.get_bool("MASTER_REAL_IP_AUTOSYNC_ENABLED", _env_bool("MASTER_REAL_IP_AUTOSYNC_ENABLED", False)),
    # Эмитить ли real_ip_header/real_ip_recursive в сниппет (деф. True). False — если
    # эти директивы уже заданы в базовом nginx (иначе nginx -t: duplicate directive).
    "MASTER_REAL_IP_EMIT_DIRECTIVES": lambda: _bs.get_bool("MASTER_REAL_IP_EMIT_DIRECTIVES", _env_bool("MASTER_REAL_IP_EMIT_DIRECTIVES", True)),
    # HAPP_SUB_HEADERS(+_ENABLED) — управление HAPP через подписку (happ.su →
    # dev-docs/app-management): любые «delivery methods»-параметры едут HAPP-клиенту
    # /sub-ЗАГОЛОВКАМИ. JSON-карта {header: value} в business_settings, напр.
    # {"xray-tun-enable":"true","xray-tun-mtu":"1400"} (MTU против дропа крупных
    # UDP-пакетов в играх; xray-tun-mtu — только Android/iOS, десктоп → custom-tunnel-config
    # с полем mtu). Деф. выкл → заголовки не шлём. Только UA=happ. Санитизация+парс —
    # `xray_json.happ_sub_headers` (ASCII, без CRLF-инъекций).
    "HAPP_SUB_HEADERS_ENABLED": lambda: _bs.get_bool("HAPP_SUB_HEADERS_ENABLED", _env_bool("HAPP_SUB_HEADERS_ENABLED", False)),
    # Сырое значение (dict при JSON-объекте в business_settings, строка при env) —
    # happ_sub_headers принимает оба (get_str бы стрингифицировал объект в python-repr).
    "HAPP_SUB_HEADERS": lambda: _bs.get("HAPP_SUB_HEADERS") or _env("HAPP_SUB_HEADERS", ""),
    # SUB_INBOUND_CLIENT_STREAM_ENABLED — клиентская правка конфигурации инбаунда
    # (раздел Inbounds → «Конфигурация подключения»: владелец видит ПОЛНЫЙ
    # streamSettings инбаунда и может переопределить его целиком только для этого
    # подключения). ВКЛ по умолчанию — это БЕЗОПАСНО: инбаунд без сохранённой правки
    # отдаётся байт-в-байт как прежде, меняется только тот, что владелец правил сам
    # (идентичность ноды — host/path/sni — сохраняется). OFF = глобальный kill-switch
    # (мгновенно откатывает ВСЕ правки инбаундов к нода-дефолту). HOT-reload. Детали —
    # panel/xray_json.merge_client_stream_override, api/admin/servers.py.
    "SUB_INBOUND_CLIENT_STREAM_ENABLED": lambda: _bs.get_bool("SUB_INBOUND_CLIENT_STREAM_ENABLED", _env_bool("SUB_INBOUND_CLIENT_STREAM_ENABLED", True)),
    # SUB_TEMPLATE_CLIENT_STREAM_ENABLED — правка подключения задаётся в ШАБЛОНЕ
    # (connection_templates.client_stream_json) и применяется к инбаундам этого шаблона по
    # маркеру @tpl<id> (а не по транспорту → нет двусмысленности при двух инбаундах одного
    # транспорта). ВКЛ по умолчанию БЕЗОПАСНО: нет правок шаблонов → карта пуста → резолв
    # даёт прежнее поведение (manual-правка инбаунда). OFF = kill-switch наследования от
    # шаблона (остаются только ручные пер-инбаунд правки). HOT-reload. Резолв —
    # stores/conn_templates.resolve_client_stream, xray_api._effective_client_stream.
    "SUB_TEMPLATE_CLIENT_STREAM_ENABLED": lambda: _bs.get_bool("SUB_TEMPLATE_CLIENT_STREAM_ENABLED", _env_bool("SUB_TEMPLATE_CLIENT_STREAM_ENABLED", True)),
    # SUB_PLAIN_CLIENT_STREAM_ENABLED — применять правку инбаунда
    # (`client_stream_json`) НЕ только к JSON-подписке, но и к PLAIN (vless-ссылкам).
    # В JSON правка едет приватным `_sihastream`; в plain так нельзя (обычный клиент его
    # игнорирует) — поэтому клиентские поля правки (fp/alpn/spx/mode + xhttp `extra`)
    # кладутся прямо в query панельной ссылки (идентичность ноды — host/path/sni — из
    # панели, НЕ трогается). Инбаунд БЕЗ правки → plain-ссылка байт-в-байт как прежде.
    # Итог: plain отдаёт тот же клиентский конфиг, что и JSON (у которого та же правка).
    # ⚠️ Деф. FALSE: путь packet-up боевой (vless — аварийный fallback), включать
    # осознанно и проверить импорт на клиенте. HOT-reload. См.
    # xray_json.client_stream_url_patch / xray_api._apply_override_to_urls.
    "SUB_PLAIN_CLIENT_STREAM_ENABLED": lambda: _bs.get_bool("SUB_PLAIN_CLIENT_STREAM_ENABLED", _env_bool("SUB_PLAIN_CLIENT_STREAM_ENABLED", False)),
    # SUB_GENERIC_STRIP_GEO — для vanilla-клиентов (v2raytun/generic) вырезать
    # geo-матчеры (geoip:/geosite:/ext:) из встроенного routing/dns JSON-подписки.
    # У ПК-клиента нет geo-файлов для импортированного конфига → xray «не находит
    # файл» и ядро падает (INCY/HAPP строят гео в рантайме из routing.json — их не
    # трогаем). Деф. True (чинит коннект v2raytun; теряется только гео-сплит,
    # литеральные домены/IP остаются). HOT-reload. См. xray_json.strip_geo_from_routing.
    "SUB_GENERIC_STRIP_GEO": lambda: _bs.get_bool("SUB_GENERIC_STRIP_GEO", _env_bool("SUB_GENERIC_STRIP_GEO", True)),
    # SUB_DESKTOP_RU_DIRECT — для DESKTOP-vanilla (где гео вырезано) дописывать
    # РФ-direct литералы из core/ru_direct.json взамен geoip:ru/geosite, которые
    # sing-box ≥1.12 не умеет. Мобильным/форкам НЕ едет (у них geoip:ru). Деф. True;
    # файла нет → инъекции нет. HOT. См. xray_json.load_ru_direct/merge_ru_direct.
    "SUB_DESKTOP_RU_DIRECT": lambda: _bs.get_bool("SUB_DESKTOP_RU_DIRECT", _env_bool("SUB_DESKTOP_RU_DIRECT", True)),
    # SUB_GEO_LASTUPDATED_ENABLED — класть в профиль маршрутизации подписки
    # `LastUpdated` = mtime гео-баз на мастере. По нему HAPP/INCY решают,
    # перекачивать ли geoip.dat/geosite.dat; без него мы не могли ни попросить
    # обновить базы, ни сказать «не менялись». Метка меняется только когда базы
    # реально обновились. False → поле не ставим (поведение как раньше).
    "SUB_GEO_LASTUPDATED_ENABLED": lambda: _bs.get_bool("SUB_GEO_LASTUPDATED_ENABLED", _env_bool("SUB_GEO_LASTUPDATED_ENABLED", True)),
    # UNIT_FAIL_ALERT_ENABLED — слать владельцу в админ-форум алерт, когда
    # ночной systemd-юнит УПАЛ (OnFailure=sihaalert@%n.service →
    # scripts/unit_failed.py). Раньше падали молча: sihageo-update падал
    # полтора месяца, гео-базы протухли на 45 дней, узнали случайно (дек-2026).
    "UNIT_FAIL_ALERT_ENABLED": lambda: _bs.get_bool("UNIT_FAIL_ALERT_ENABLED", _env_bool("UNIT_FAIL_ALERT_ENABLED", True)),
    # ── Эксперименты на ДЕБАГ-ключах ──
    # Debug-ключи (Админка → Debug-ключи, sub_cache.mark_debug_device) можно
    # снабжать ЭКСПЕРИМЕНТАЛЬНЫМ конфигом, который применяется ТОЛЬКО к ним в /sub
    # (обычных не касается; /sub для debug обходит кэш → видно мгновенно). Основной
    # способ — ПЕР-КЛЮЧ `devices.debug_config` (правится прямо в карточке ключа:
    # disable_geo_strip + container_override), см. xray_json.sanitize_debug_config /
    # debug_keep_geo / debug_container_override + api/admin/debug_keys.
    #
    # SUB_DEBUG_DISABLE_GEO_STRIP — ГЛОБАЛЬНЫЙ дефолт для гео-эксперимента: применяется
    # к debug-ключам, у которых пер-ключ `disable_geo_strip` НЕ задан. True = на
    # debug-ключах НЕ резать гео для desktop-vanilla (v2raytun), отдать полный
    # Xray-конфиг с geoip/geosite (проверить ядро Xray/голос). ⚠️ на ОБЫЧНОМ Windows
    # это роняет sing-box — потому ТОЛЬКО debug. Деф. False. Пер-ключ значение в
    # debug_config важнее этого флага. См. xray_json.debug_keep_geo.
    "SUB_DEBUG_DISABLE_GEO_STRIP": lambda: _bs.get_bool("SUB_DEBUG_DISABLE_GEO_STRIP", _env_bool("SUB_DEBUG_DISABLE_GEO_STRIP", False)),
    # SUB_JSON_POLICY_RELAX — смягчить тайминги полузакрытых соединений в
    # policy.level 8. OFF (дефолт) = текущие жёсткие uplinkOnly/downlinkOnly=1
    # (поведение байт-в-байт как раньше). ON = подставить значения из
    # SUB_JSON_POLICY_UPLINK_ONLY/DOWNLINK_ONLY (дефолты 2/5 = дефолты xray),
    # чтобы idle/полузакрытые соединения (видео) не рвались раньше времени.
    # Всё hot-reload через business_settings. Влияет на ВСЕХ клиентов JSON-
    # подписки (INCY/HAPP/v2raytun) — включать наблюдая, что INCY не деградировал.
    "SUB_JSON_POLICY_RELAX":        lambda: _bs.get_bool("SUB_JSON_POLICY_RELAX", _env_bool("SUB_JSON_POLICY_RELAX", False)),
    "SUB_JSON_POLICY_UPLINK_ONLY":  lambda: _bs.get_int("SUB_JSON_POLICY_UPLINK_ONLY", _env_int("SUB_JSON_POLICY_UPLINK_ONLY", 2)),
    "SUB_JSON_POLICY_DOWNLINK_ONLY": lambda: _bs.get_int("SUB_JSON_POLICY_DOWNLINK_ONLY", _env_int("SUB_JSON_POLICY_DOWNLINK_ONLY", 5)),
    # SUB_JSON_CLIENT_STATS — движок client-side статистики в JSON-подписке
    # (`stats`-объект + `policy.system.statsOutbound*`). OFF (дефолт) = НЕ отдаём
    # `stats` и НЕ ставим stats-флаги: клиенту статистика не нужна (трафик считает
    # НОДА через xray API), а per-connection счётчики грузят слабые устройства
    # (HAPP). ON = прежнее поведение (stats:{} + system.stats* true). hot-reload;
    # влияет на ВСЕХ клиентов (INCY/HAPP/v2raytun). Логи отдельно — SUB_JSON_LOGLEVEL.
    "SUB_JSON_CLIENT_STATS":        lambda: _bs.get_bool("SUB_JSON_CLIENT_STATS", _env_bool("SUB_JSON_CLIENT_STATS", False)),
    # Интервал пинга observatory JSON-контейнера. Общий (для INCY/v2raytun/generic)
    # + отдельный для HAPP: HAPP медленнее INCY детектит мёртвый outbound и
    # перекидывает трафик → ему даём короткий интервал (частый пинг = быстрый
    # failover). Формат xray: "5m"/"60s"/"1m". HOT-reload через business_settings.
    # Дефолты: общий 5m (как раньше), HAPP 1m. Пусто → фолбэк на общий.
    "SUB_JSON_OBSERVATORY_INTERVAL":      lambda: _bs.get_str("SUB_JSON_OBSERVATORY_INTERVAL", _env("SUB_JSON_OBSERVATORY_INTERVAL", "5m")),
    "SUB_JSON_OBSERVATORY_INTERVAL_HAPP": lambda: _bs.get_str("SUB_JSON_OBSERVATORY_INTERVAL_HAPP", _env("SUB_JSON_OBSERVATORY_INTERVAL_HAPP", "1m")),
    # Таймаут ОДНОГО ping-зонда observatory (burstObservatory.pingConfig.timeout):
    # сколько ждать ответа зонда, прежде чем счесть outbound недоступным. Формат
    # xray: "5s"/"10s". Дефолт 5s (как было хардкодом). Под ТСПУ/высоким пингом
    # поднять до 10s, чтобы медленный, но живой узел не выпадал из балансера.
    # HOT-reload. Только burstObservatory (leastLoad/random/roundRobin);
    # классический observatory (leastPing) поля timeout не имеет.
    "SUB_JSON_OBSERVATORY_TIMEOUT":       lambda: _bs.get_str("SUB_JSON_OBSERVATORY_TIMEOUT", _env("SUB_JSON_OBSERVATORY_TIMEOUT", "5s")),
    # SUB_JSON_PING_URL — HTTP-адрес зонда observatory (generate_204), которым
    # балансер leastLoad/observatory меряет RTT каждого outbound. HTTP (не https)
    # намеренно — клиент показывает меньший пинг. Дефолт — gstatic (Google anycast,
    # самый отказоустойчивый generate_204; реже отдаёт н/д, чем cp.cloudflare).
    # HOT-reload через business_settings — меняется в админке без деплоя, применяется
    # на следующем /sub. Пусто → фолбэк на дефолт в xray_json._ping_url.
    "SUB_JSON_PING_URL":                  lambda: _bs.get_str("SUB_JSON_PING_URL", _env("SUB_JSON_PING_URL", "http://www.gstatic.com/generate_204")),
    # SUB_CDN_FINGERPRINT — uTLS-фингерпринт (tlsSettings.fingerprint) КЛИЕНТСКИХ
    # CDN-обход-outbound'ов (cdn-reserve/АВТО-резерв + cdn-svoboda/СВОБОДА). Значения
    # xray uTLS: chrome/firefox/safari/ios/android/edge/randomized/randomizednoalpn;
    # пусто → поле не добавляется. **Дефолт ПУСТО (выкл)** — обход годами работал БЕЗ
    # фингерпринта (эталонная инструкция его не задаёт), клиенты слали свой дефолтный
    # ClientHello и это проходило. Дефолт `chrome` оказался вреден: залежавшийся
    # `qq` в карточке фронта (`cdn_fronts.params.fingerprint`) + честь этого params
    # ломали HAPP на LTE (INCY/HAPP-WiFi терпели, HAPP-LTE — нет). Поэтому фингерпринт
    # теперь **только глобальный** (этот флаг), per-front override УБРАН из
    # xray_json.build_cdn_outbound — стародавнее значение в карточке фронта больше не
    # может втащить фингерпринт молча. Включать — осознанно, глобально здесь.
    # HOT-reload, применяется на следующем /sub.
    "SUB_CDN_FINGERPRINT":                 lambda: _bs.get_str("SUB_CDN_FINGERPRINT", _env("SUB_CDN_FINGERPRINT", "")),
    # SUB_CDN_XHTTP_KEEPALIVE — добавлять ли `extra.xmux`-keepalive в КЛИЕНТСКИЕ
    # CDN-обход-outbound'ы (cdn-reserve/cdn-svoboda). **Дефолт False** — эталонная
    # инструкция обхода через CDN клиента БЕЗ mux/xmux (только packet-up+padding),
    # и HAPP на WiFi работает без него; xmux (мультиплекс/reuse) через CDN может
    # мешать. Включать ТОЛЬКО как эксперимент, если реально ловишь HAPP idle-обрывы.
    # (Основные не-CDN xhttp-каналы по-прежнему за `SUB_JSON_XHTTP_KEEPALIVE`.)
    "SUB_CDN_XHTTP_KEEPALIVE":             lambda: _bs.get_bool("SUB_CDN_XHTTP_KEEPALIVE", _env_bool("SUB_CDN_XHTTP_KEEPALIVE", False)),
    # ANTI_SHARE_ENABLED — включён ли крон enforce_anti_share (kick клиентов,
    # активных одновременно на ≥2 серверах). Дефолт False: ссылки теперь
    # зашифрованы и привязаны к x-HWID (утечка конфига маловероятна), а
    # heartbeat-окно onlines давало ложные срабатывания при роуминге/failover.
    # hot-reload: включить обратно можно из админки (business_settings).
    "ANTI_SHARE_ENABLED":          lambda: _bs.get_bool("ANTI_SHARE_ENABLED", _env_bool("ANTI_SHARE_ENABLED", False)),
    "SUB_PROFILE_UPDATE_INTERVAL": lambda: _bs.get_int("SUB_PROFILE_UPDATE_INTERVAL", _env_int("SUB_PROFILE_UPDATE_INTERVAL", 24)),
    "SESSION_TTL_DAYS":            lambda: _bs.get_int("SESSION_TTL_DAYS", _env_int("SESSION_TTL_DAYS", 30)),
    "ENTRY_TOKEN_TTL_DAYS":        lambda: _bs.get_int("ENTRY_TOKEN_TTL_DAYS", _env_int("ENTRY_TOKEN_TTL_DAYS", 90)),
    "EMAIL_CODE_RATE_LIMIT":       lambda: _bs.get_int("EMAIL_CODE_RATE_LIMIT", _env_int("EMAIL_CODE_RATE_LIMIT", 5)),
    # ⚠️ деф. FALSE (правило владельца, дек-2026): НА ПОЧТУ уходит только
    # важное — чек о пополнении и коды входа (category="transactional").
    # Напоминания/нуджи/реф-события (category="promo") идут ТОЛЬКО в Telegram;
    # письмом — лишь если владелец сам включит флаг в business_settings.
    "ENABLE_PROMO_EMAILS":         lambda: _bs.get_bool("ENABLE_PROMO_EMAILS", _env_bool("ENABLE_PROMO_EMAILS", False)),
    "SUB_MAX_UNIQUE_IPS":          lambda: _bs.get_int("SUB_MAX_UNIQUE_IPS", _env_int("SUB_MAX_UNIQUE_IPS", 8)),
    "SUB_IP_WINDOW_DAYS":          lambda: _bs.get_int("SUB_IP_WINDOW_DAYS", _env_int("SUB_IP_WINDOW_DAYS", 7)),
    "SUB_IP_GROUP_PREFIX_V4":      lambda: _bs.get_int("SUB_IP_GROUP_PREFIX_V4", _env_int("SUB_IP_GROUP_PREFIX_V4", 24)),
    "SUB_IP_GROUP_PREFIX_V6":      lambda: _bs.get_int("SUB_IP_GROUP_PREFIX_V6", _env_int("SUB_IP_GROUP_PREFIX_V6", 64)),
    "SUB_EXEMPT_IPS":              _hot_sub_exempt_ips,
    # Экран выбора приложения / крипто-энкодеры ссылок (hot-reload, чтобы
    # админ мог включать/выключать без рестарта). Ключи/URL/pubkey — статические.
    "APP_PICKER_ENABLED":              lambda: _bs.get_bool("APP_PICKER_ENABLED", _env_bool("APP_PICKER_ENABLED", True)),
    "APP_LINK_INCY_CRYPT1_ENABLED":    lambda: _bs.get_bool("APP_LINK_INCY_CRYPT1_ENABLED", _env_bool("APP_LINK_INCY_CRYPT1_ENABLED", True)),
    "APP_LINK_HAPP_CRYPT5_ENABLED":    lambda: _bs.get_bool("APP_LINK_HAPP_CRYPT5_ENABLED", _env_bool("APP_LINK_HAPP_CRYPT5_ENABLED", True)),
    "APP_LINK_V2RAYTUN_CRYPT_ENABLED": lambda: _bs.get_bool("APP_LINK_V2RAYTUN_CRYPT_ENABLED", _env_bool("APP_LINK_V2RAYTUN_CRYPT_ENABLED", True)),
    "APP_LINK_PROVIDER_NAME":          lambda: _bs.get_str("APP_LINK_PROVIDER_NAME", _env("APP_LINK_PROVIDER_NAME", "SihaVPN")),
}


def __getattr__(name: str):
    """PEP 562: динамический lookup для бизнес-переменных.
    Вызывается только если имя не найдено в module dict."""
    getter = _HOT_KEYS.get(name)
    if getter is None:
        raise AttributeError(f"module 'core.config' has no attribute {name!r}")
    return getter()


# ═════════════ Бонус-режимы (cpa | revshare | sub_trial) ═════════════
# BONUS_MODE (business_settings) — единый переключатель бонус-схемы, вытеснивший
# булев PROMO_MODE. Back-compat: пусто/неизвестно → выводим из старого PROMO_MODE
# (True=cpa, False=revshare), поэтому существующие прод-настройки не ломаются.
#   • cpa       — маркетинговая CPA-схема (повышенный welcome + бонус за 1-е устр-во).
#   • revshare  — стандарт: реф-процент с пополнений (дефолт).
#   • sub_trial — 3-й режим: новичок жмёт «Получить пробный доступ» → подписка на
#                 N дней выбранного тарифа, БЕЗ денег на баланс; баланс-бонусы off.
_BONUS_MODES = ("cpa", "revshare", "sub_trial")


def resolve_bonus_mode(bonus_mode_raw: str, promo_mode: bool) -> str:
    """Чистая: эффективный бонус-режим. BONUS_MODE — источник правды; пусто/мусор
    → back-compat из PROMO_MODE (cpa/revshare)."""
    m = (bonus_mode_raw or "").strip().lower()
    if m in _BONUS_MODES:
        return m
    return "cpa" if promo_mode else "revshare"


def bonus_mode() -> str:
    """Текущий эффективный бонус-режим (hot-reload)."""
    return resolve_bonus_mode(
        _bs.get_str("BONUS_MODE", _env("BONUS_MODE", "")),
        _bs.get_bool("PROMO_MODE", _env_bool("PROMO_MODE", False)),
    )


def balance_bonus_enabled() -> bool:
    """В режиме sub_trial баланс-бонусы (welcome за подписку/регистрацию) заменены
    пробной подпиской → выключены. В cpa/revshare — включены (как раньше)."""
    return bonus_mode() != "sub_trial"
